"""First-party zero-trust backend for Docker Console (`dockerctl`).

Security & Functional Invariants:
- Fixed-argument subprocess execution (`shell=False`), zero `docker exec` exposure.
- Hard protection of `miot_central` against `stop`, `remove`, and restart-policy downgrade (resolved by
  both name AND container ID, returning `403 PROTECTED_CONTAINER` even inside batch operations), plus
  explicit confirmation for `miot_central` restart.
- Permanent protection against directly mounting `/data/docker` or `/nas/pool0/*/bak` in all modes.
- Dual-mode Compose audit & binary trust: strict normal baseline by default, with out-of-band
  `root SSH` host-privilege mode (`DISABLED -> PENDING -> ENABLED`) unlocking host capabilities and
  custom Compose binaries only after explicit grouped risk confirmation.
- Deterministic structured error codes (`PROTECTED_CONTAINER`, `PROTECTED_HOST_PATH_DENIED`,
  `HOST_PRIVILEGE_CONFIRM_REQUIRED`, `PORT_CONFLICT`, `PULL_TIMEOUT`, `IMAGE_NOT_FOUND`,
  `MOUNT_PERMISSION_DENIED`, `CONTAINER_IN_USE`, `DAEMON_UNAVAILABLE`).
- Persistent pull-time metadata (`pulledAtMs`) supporting `pulled_desc`, `pulled_asc`, `created_desc`.
"""

from __future__ import annotations

import argparse
import copy
import datetime
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import math
import os
import posixpath
import queue
import re
import secrets
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any
from collections.abc import Callable, Collection, Iterator, Mapping

from ..download_labels import MANAGED_CONTAINER_LABEL_KEY
from ..notification_reporter import HubNotificationReporter
from .docker_container_upgrade import (
    BACKUP_NAME_MARKER,
    NO_HEALTHCHECK_STABILITY_SEC,
    UPGRADE_POLL_INTERVAL_SEC,
    UPGRADE_TX_ID_RE,
    UPGRADE_VOLUME_NON_ROLLBACK_WARNING,
    ContainerUpgradeConfirmationRequired,
    DockerEngineApiError,
    DockerEngineClient,
    build_recreate_spec,
    classify_engine_api_error,
    collect_container_upgrade_risk_findings,
    compute_healthcheck_timeout_sec,
)
from ..operations import (
    ACTIVE_OP_STATUSES,
    DockerPullProgressParser,
    OperationConflictError,
    build_operation_public_view,
    format_progress_bytes,
    reconcile_interrupted_operations,
    run_streaming_command,
    save_operation_state_snapshot,
)
from ..root_approval import PENDING_TTL_SEC, RootApprovalStore
from ..security import (
    DataPoolSandbox,
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    atomic_write_private_bytes,
    atomic_write_private_json,
    ensure_private_dir,
    is_forbidden_ssrf_ip,
    load_native_access_and_proxy_token,
    read_private_json,
    sigterm_shutdown_context,
    unwrap_ip_addresses,
)

try:
    from .. import log_utils as _dk_log_utils
except ImportError:  # pragma: no cover - isolated fallback
    _dk_log_utils = None  # type: ignore[assignment]

HOST_PRIVILEGE_PENDING_TTL_SEC = PENDING_TTL_SEC


def _dk_log(level: int, event: str, *, persist: bool = False, **fields: Any) -> None:
    if _dk_log_utils is not None:
        _dk_log_utils.log_event(_dk_log_utils.get_service_logger("dockerctl"), level, event, persist=persist, **fields)


def _upgrade_state_name(state: Any) -> str:
    if isinstance(state, dict):
        status = state.get("Status")
        # Docker marks a container dead before its removal finishes.
        if status == "removing":
            return status
        for flag in ("Dead", "Restarting", "Paused"):
            if state.get(flag):
                return flag.lower()
        if status in ("paused", "restarting", "dead"):
            return status
        if status in ("running", "created", "exited") and state.get("Running") is (status == "running"):
            return status
    return "unknown"


def _matches_upgrade_state(state: Any, *, running: bool) -> bool:
    return _upgrade_state_name(state) in (("running",) if running else ("created", "exited"))


VALID_RESTART_POLICIES = ("no", "always", "unless-stopped", "on-failure")
VALID_IMAGE_SORTS = ("pulled_desc", "pulled_asc", "created_desc")
CONTAINER_ID_OR_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
IMAGE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{1,255}$")
STACK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
OPERATION_ID_RE = re.compile(r"^dk-op-[0-9a-f]{12}$")
MAX_RETAINED_OPERATIONS = 64
OVERVIEW_FINISHED_WINDOW_MS = 5 * 60 * 1000
OVERVIEW_PROBE_WORKERS = 4
OVERVIEW_CACHE_TTL_SEC = 1.5
COMPOSE_PROBE_CACHE_TTL_SEC = 30.0
_CONTAINER_INSPECT_FORMAT = (
    '{"id":{{json .Id}},'
    '"restartPolicy":{{json .HostConfig.RestartPolicy.Name}},'
    '"nanoCpus":{{json .HostConfig.NanoCpus}},'
    '"memory":{{json .HostConfig.Memory}},'
    '"labels":{{if and .Config .Config.Labels}}'
    '{"com.docker.compose.project":{{json (index .Config.Labels "com.docker.compose.project")}},'
    '"com.xiaomi-nas-plugin-hub.managed":{{json (index .Config.Labels "com.xiaomi-nas-plugin-hub.managed")}},'
    '"io.xiaomi.pluginhub.managed":{{json (index .Config.Labels "io.xiaomi.pluginhub.managed")}}}'
    '{{else}}{}{{end}},'
    '"image":{{json .Image}},'
    '"mounts":{{json .Mounts}},'
    '"networks":{{json .NetworkSettings.Networks}},'
    '"state":{{if .State}}'
    '{"Status":{{json .State.Status}},'
    '"Running":{{json .State.Running}},'
    '"Paused":{{json .State.Paused}},'
    '"Restarting":{{json .State.Restarting}},'
    '"Dead":{{json .State.Dead}}}'
    '{{else}}null{{end}}}'
)


@dataclass(frozen=True)
class _ContainerInspectResult:
    items: dict[str, dict[str, Any]] | None = None
    strict_error: SecurityBoundaryError | None = None
_DOCKER_PS_STATES = frozenset({"created", "restarting", "running", "removing", "paused", "exited", "dead"})
DEFAULT_COMPOSE_VERSION = "v2.40.3"
DEFAULT_COMPOSE_ARM64_URL = (
    "https://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-aarch64"
)
DEFAULT_COMPOSE_DAOCLOUD_URL = "https://files.m.daocloud.io/" + DEFAULT_COMPOSE_ARM64_URL.removeprefix("https://")
COMPOSE_DOWNLOAD_SOURCES = {
    DEFAULT_COMPOSE_ARM64_URL: "GitHub",
    DEFAULT_COMPOSE_DAOCLOUD_URL: "DaoCloud",
}
COMPOSE_PROBE_BYTES = 256 * 1024
COMPOSE_PROBE_TIMEOUT_SEC = 8.0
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
NAMED_VOLUME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
SYSTEM_NETWORK_NAMES = frozenset({"bridge", "host", "none", "miot_internal", "docker_gwbridge"})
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


def _read_stream_tail_bounded(stream: Any, max_bytes: int, *, overflow_seen: list[bool] | None = None) -> bytes:
    """Read a subprocess pipe while retaining at most `max_bytes` in RAM (0-swap OOM guard)."""
    if stream is None:
        return b""
    buf = bytearray()
    try:
        while True:
            chunk = stream.read(16384)
            if not chunk:
                break
            if overflow_seen is not None and len(buf) + len(chunk) > max_bytes:
                overflow_seen[0] = True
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
    except OSError as exc:
        raise SecurityBoundaryError(
            "DAEMON_UNAVAILABLE",
            "未找到宿主机 Docker 客户端二进制或守护进程尚未就绪",
            int(HTTPStatus.SERVICE_UNAVAILABLE),
        ) from exc

    out_holder: list[bytes] = [b""]
    stdout_overflow = [False]
    err_holder: list[bytes] = [b""]
    t_out = threading.Thread(
        target=lambda: out_holder.__setitem__(0, _read_stream_tail_bounded(proc.stdout, max_stdout_bytes, overflow_seen=stdout_overflow)),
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
    structured_output = "--format" in argv[1:] or "inspect" in argv[1:] or (len(argv) >= 3 and argv[1] in ("volume", "network") and argv[2] == "ls")
    if rc == 0 and structured_output and (stdout_overflow[0] or t_out.is_alive()):
        raise SecurityBoundaryError("DOCKER_OUTPUT_TOO_LARGE", "Docker 清单输出超过读取上限或未完整返回，请刷新后重试", int(HTTPStatus.BAD_GATEWAY))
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
    head, sep, tail = repo.partition("/")
    if not sep:
        return repo
    if head == "docker.io":
        sub_head, sub_sep, sub_tail = tail.partition("/")
        if sub_sep and sub_head == "library":
            return sub_tail
        return tail
    if head == "library" and "/" not in tail:
        return tail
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


HOST_PRIVILEGE_BOUNDARY_WARNING = (
    "宿主级权限模式风险边界提示：一旦部署 privileged、Docker Socket、高危内核能力或宿主机系统/父级目录挂载，"
    "获得这些能力的容器在客观上即具备等效宿主机 root 的控制权，可能绕过 dockerctl 直接影响 miot_central、"
    "宿主机 /bak 目录或修改系统文件。本项目仅自身不主动破坏 /data/docker、/nas/pool0/*/bak 与 miot_central，"
    "不宣称对等效 root 容器提供绝对隔离；撤销宿主级授权后仅阻止后续高权限操作与非官方 Compose 引擎执行，"
    "不会自动停止或销毁已运行容器。"
)
COMPOSE_DIGEST_TRUST_SOURCES = (
    "official_trusted",
    "host_privileged_user_sha256",
    "host_privileged_recorded_sha256",
)
_PROTECTED_BACKUP_LOGICAL_RE = re.compile(r"^/nas/pool0/[^/]+/bak(?:/.*)?$")
HOST_AFFECTING_BIND_MODES = frozenset({"shared", "rshared", "slave", "rslave", "z", "Z"})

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
HOST_PRIVILEGE_EXTRA_SAFE_SERVICE_KEYS = frozenset(
    {
        "dns",
        "dns_search",
        "extra_hosts",
        "hostname",
        "domainname",
        "mac_address",
        "shm_size",
        "ulimits",
        "stop_grace_period",
        "stop_signal",
        "stdin_open",
        "tty",
        "init",
        "mem_limit",
        "cpus",
        "pids_limit",
    }
)
ALLOWED_HOST_PRIVILEGE_NET_DRIVERS = frozenset(
    {"bridge", "none", "macvlan", "ipvlan", "host", "overlay"}
)
ALLOWED_HOST_PRIVILEGE_BIND_MODES = frozenset(
    {
        "ro",
        "rw",
        "z",
        "Z",
        "rprivate",
        "private",
        "rshared",
        "shared",
        "rslave",
        "slave",
        "cached",
        "delegated",
        "consistent",
        "nocopy",
    }
)


class HostPrivilegeConfirmationRequired(SecurityBoundaryError):
    """409 confirmation prompt carrying grouped host-privilege findings and warning."""

    def __init__(
        self,
        message: str,
        *,
        findings: list[dict[str, Any]],
        warning: str = HOST_PRIVILEGE_BOUNDARY_WARNING,
        action_kind: str = "compose_up",
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            "HOST_PRIVILEGE_CONFIRM_REQUIRED",
            message,
            int(HTTPStatus.CONFLICT),
        )
        self.findings = copy.deepcopy(findings)
        self.warning = warning
        self.action_kind = action_kind
        self.extra = copy.deepcopy(extra) if extra else {}

    def to_details(self) -> dict[str, Any]:
        return {
            "actionKind": self.action_kind,
            "findings": copy.deepcopy(self.findings),
            "warning": self.warning,
            **copy.deepcopy(self.extra),
        }

    def to_payload(self) -> dict[str, Any]:
        return {
            "ok": False,
            "errorCode": self.code,
            "error": self.message,
            **self.to_details(),
        }


class HostPrivilegeStore(RootApprovalStore):
    name = "host-privilege"
    label = "宿主级权限模式"
    error_prefix = "HOST_PRIVILEGE"
    status_key = "hostPrivilege"
    cli_command = "python3 /data/plugin/dockerctl/current/server.py host-privilege"

    def get_status(self) -> dict[str, Any]:
        return {
            **super().get_status(),
            "sshRequestCommand": f"{self.cli_command} request",
            "sshRevokeCommand": f"{self.cli_command} revoke",
        }

    def request_cli(self) -> dict[str, Any]:
        self._require_root_for_cli()
        return self._apply_transition("request")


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

    scalar_syntax_check = re.sub(r"\$\{[A-Za-z_][A-Za-z0-9_]{0,127}(?::?-[^{}$]*)?\}", "", raw_val)
    if raw_val.startswith(("&", "*", "!", "|", ">")) or any(
        c in scalar_syntax_check for c in ("{", "}", "[", "]")
    ):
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
        except (ValueError, RecursionError) as exc:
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
    try:
        parsed, next_idx = _parse_strict_yaml_tokens(tokens, 0, 0)
    except (ValueError, RecursionError) as exc:
        raise SecurityBoundaryError("UNSUPPORTED_COMPOSE_SYNTAX", "Compose 数值或嵌套结构无效", 400) from exc
    if next_idx != len(tokens) or not isinstance(parsed, dict):
        raise SecurityBoundaryError(
            "UNSUPPORTED_COMPOSE_SYNTAX",
            "Compose 顶层必须为单一映射对象",
            int(HTTPStatus.BAD_REQUEST),
        )
    return parsed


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


_FINDING_CATEGORY_META: dict[str, tuple[str, str]] = {
    "privileged": (
        "特权模式 (privileged)",
        "容器将获得宿主机内核几乎全部特权，客观上等效于宿主机 root。",
    ),
    "host_namespace": (
        "宿主机命名空间共享",
        "容器直接共享宿主机网络、进程 (PID)、IPC、UTS 或用户命名空间，可能观测或操控宿主机进程与端口。",
    ),
    "host_devices": (
        "宿主机设备直通 (devices)",
        "将宿主机硬件或内核设备节点直接映射进容器。",
    ),
    "kernel_capabilities_and_security": (
        "内核能力与安全策略放宽",
        "授予非常规 Linux Capabilities、放宽 seccomp/AppArmor/no-new-privileges，或调整 sysctls/附加组。",
    ),
    "host_bind_mounts": (
        "宿主机路径与挂载选项",
        "数据池外的路径必须事先存在。挂载传播或 SELinux 重标记也可能影响宿主机上的挂载与文件访问。",
    ),
    "external_resources": (
        "外部非受管资源与扩展网络",
        "引用外部已有卷/网络、全局名称、macvlan/host 网络驱动或继承其他容器挂载卷。",
    ),
}


class _HostPrivilegeFindingsCollector:
    """Group host-privileged capabilities by impact category without duplicate YAML-key spam."""

    def __init__(self) -> None:
        self._buckets: dict[str, dict[str, Any]] = {}

    def add(self, category: str, item: str, *, high_risk: bool = False) -> None:
        title, summary = _FINDING_CATEGORY_META.get(category, (category, category))
        bucket = self._buckets.get(category)
        if bucket is None:
            bucket = {
                "category": category,
                "title": title,
                "summary": summary,
                "items": [],
                "highRisk": False,
                "_seen": set(),
            }
            self._buckets[category] = bucket
        if high_risk:
            bucket["highRisk"] = True
        if item not in bucket["_seen"]:
            bucket["_seen"].add(item)
            bucket["items"].append(item)

    def to_list(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for cat in _FINDING_CATEGORY_META:
            bucket = self._buckets.get(cat)
            if bucket is not None:
                out.append(
                    {
                        "category": bucket["category"],
                        "title": bucket["title"],
                        "summary": bucket["summary"],
                        "items": list(bucket["items"]),
                        "highRisk": bool(bucket["highRisk"]),
                    }
                )
        for cat, bucket in self._buckets.items():
            if cat not in _FINDING_CATEGORY_META:
                out.append(
                    {
                        "category": bucket["category"],
                        "title": bucket["title"],
                        "summary": bucket["summary"],
                        "items": list(bucket["items"]),
                        "highRisk": bool(bucket["highRisk"]),
                    }
                )
        return out


def _is_protected_posix_path(norm_posix: str) -> bool:
    cleaned = posixpath.normpath("/" + norm_posix.lstrip("/")) if norm_posix.startswith("/") else norm_posix
    if cleaned == "/data/docker" or cleaned.startswith("/data/docker/"):
        return True
    return bool(_PROTECTED_BACKUP_LOGICAL_RE.fullmatch(cleaned))


def _resolved_posix_path(resolved: Path) -> str:
    res_posix = resolved.as_posix()
    if os.name == "nt":
        res_posix = re.sub(r"^[A-Za-z]:", "", res_posix)
        if not res_posix.startswith("/"):
            res_posix = "/" + res_posix.lstrip("/")
    return posixpath.normpath(res_posix)


def _assert_not_protected_host_path(
    raw_path: str,
    sandbox: DataPoolSandbox,
    *,
    allow_host_privilege: bool = True,
    resolved_paths: set[str] | None = None,
) -> str:
    """Enforce the permanent hard red line blocking `/data/docker` and `/nas/pool0/*/bak` in all modes."""
    invalid_code = "INVALID_VOLUME_SPEC" if allow_host_privilege else "SYSTEM_MOUNT_DENIED"
    invalid_status = int(HTTPStatus.BAD_REQUEST) if allow_host_privilege else int(HTTPStatus.FORBIDDEN)
    if (
        not isinstance(raw_path, str)
        or not raw_path.strip()
        or "\x00" in raw_path
        or "\\" in raw_path
        or any(ord(c) < 32 or ord(c) == 127 for c in raw_path)
    ):
        raise SecurityBoundaryError(invalid_code, "宿主机挂载路径格式非法或包含控制字符", invalid_status)
    if re.match(r"^[A-Za-z]:", raw_path) or not raw_path.startswith("/"):
        raise SecurityBoundaryError(invalid_code, "宿主机挂载路径必须为有效的 POSIX 绝对路径", invalid_status)

    raw_parts = [seg for seg in raw_path.split("/") if seg != ""]
    norm = posixpath.normpath("/" + "/".join(raw_parts))
    if _is_protected_posix_path(norm):
        raise SecurityBoundaryError(
            "PROTECTED_HOST_PATH_DENIED",
            f"永久安全红线禁止直接挂载固件受保护路径（/data/docker 或 /nas/pool0/*/bak）: {norm}",
            int(HTTPStatus.FORBIDDEN),
        )

    cand_paths: list[Path] = [Path(norm)]
    if norm == "/nas/pool0" or norm.startswith("/nas/pool0/"):
        rest = norm[len("/nas/pool0") :].lstrip("/")
        cand_paths.append(sandbox._raw_pool_mount / rest if rest else sandbox._raw_pool_mount)
        cand_paths.append(sandbox.pool_mount / rest if rest else sandbox.pool_mount)
        uid_prefix = f"{sandbox.uid_num}/"
        if rest == sandbox.uid_num or rest.startswith(uid_prefix):
            owner_rest = rest[len(sandbox.uid_num) :].lstrip("/")
            owner_sub = f"{sandbox.owner_id}/{owner_rest}" if owner_rest else sandbox.owner_id
            cand_paths.append(sandbox._raw_pool_mount / owner_sub)
            cand_paths.append(sandbox.pool_mount / owner_sub)

    pool_roots: list[Path] = []
    for p_root in (sandbox._raw_pool_mount, sandbox.pool_mount):
        try:
            pool_roots.append(p_root.resolve(strict=False))
        except OSError:
            pool_roots.append(p_root)

    for cand in cand_paths:
        try:
            resolved = cand.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise SecurityBoundaryError(invalid_code, "无法核实宿主机挂载路径", invalid_status) from exc
        for p_root in pool_roots:
            try:
                rel = resolved.relative_to(p_root)
                if resolved_paths is not None:
                    resolved_paths.add(posixpath.normpath("/nas/pool0/" + rel.as_posix()))
                if len(rel.parts) >= 2 and rel.parts[1] == "bak":
                    raise SecurityBoundaryError(
                        "PROTECTED_HOST_PATH_DENIED",
                        f"永久安全红线禁止通过路径别名或符号链接挂载固件备份目录 (/nas/pool0/*/bak): {norm}",
                        int(HTTPStatus.FORBIDDEN),
                    )
            except ValueError:
                pass
        res_posix = _resolved_posix_path(resolved)
        if resolved_paths is not None:
            resolved_paths.add(res_posix)
        if _is_protected_posix_path(res_posix):
            raise SecurityBoundaryError(
                "PROTECTED_HOST_PATH_DENIED",
                f"永久安全红线禁止通过路径别名或符号链接挂载受保护目录 ({res_posix}): {norm}",
                int(HTTPStatus.FORBIDDEN),
            )
    return norm


def _is_high_risk_host_mount(
    norm_path: str,
    *,
    mode_tokens: Collection[str] = (),
    owner_id: str = "",
) -> bool:
    if HOST_AFFECTING_BIND_MODES.intersection(mode_tokens):
        return True
    low = norm_path.lower()
    if low in (
        "/",
        "/var",
        "/var/run",
        "/run",
        "/var/run/docker.sock",
        "/run/docker.sock",
        "/etc",
        "/data",
        "/data/plugin",
        "/root",
        "/proc",
        "/sys",
        "/dev",
        "/boot",
        "/usr",
        "/lib",
        "/lib64",
        "/bin",
        "/sbin",
        "/nas",
        "/nas/pool0",
    ):
        return True
    if owner_id and low in (f"/nas/pool0/{owner_id.lower()}", f"/nas/pool0/{owner_id.lstrip('u').lower()}"):
        return True
    if re.fullmatch(r"/nas/pool0/[^/]+", low):
        return True
    return any(
        low.startswith(prefix)
        for prefix in (
            "/var/run/docker.sock",
            "/run/docker.sock",
            "/etc/",
            "/data/plugin/",
            "/proc/",
            "/sys/",
            "/dev/",
        )
    )


def _protected_parent_exposure_note(norm_path: str) -> str:
    low = norm_path.lower()
    if low == "/":
        return "（注意：该父级目录包含受保护路径 /data/docker 与 /nas/pool0/*/bak）"
    if low == "/data":
        return "（注意：该父级目录包含受保护路径 /data/docker）"
    if low in ("/nas", "/nas/pool0") or re.fullmatch(r"/nas/pool0/[^/]+", low):
        return "（注意：该父级目录包含受保护路径 /nas/pool0/*/bak）"
    return ""


def _assert_no_control_chars(node: Any, *, field_name: str) -> None:
    if isinstance(node, str):
        if "\x00" in node or any(ord(c) < 32 and c not in ("\t", "\n", "\r") or ord(c) == 127 for c in node):
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_YAML",
                f"Compose 字段 {field_name} 包含非法控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        return
    if isinstance(node, list):
        for idx, item in enumerate(node):
            _assert_no_control_chars(item, field_name=f"{field_name}[{idx}]")
        return
    if isinstance(node, dict):
        for k, v in node.items():
            if not isinstance(k, str):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"Compose 字段 {field_name} 映射键必须为字符串",
                    int(HTTPStatus.BAD_REQUEST),
                )
            _assert_no_control_chars(k, field_name=f"{field_name}.<key>")
            _assert_no_control_chars(v, field_name=f"{field_name}.{k}")


def _parse_short_bind_mode_tokens(
    mode_tokens: list[str],
) -> tuple[bool | None, dict[str, Any], str | None]:
    read_only_opt: bool | None = None
    bind_opt: dict[str, Any] = {"create_host_path": False}
    consistency_opt: str | None = None
    for tok in mode_tokens:
        if tok == "nocopy":
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "宿主机绑定挂载不支持 nocopy 选项（仅适用于命名卷）",
                int(HTTPStatus.BAD_REQUEST),
            )
        if tok in ("ro", "rw"):
            val = tok == "ro"
            if read_only_opt is not None and read_only_opt != val:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "卷挂载模式不能同时指定 ro 与 rw",
                    int(HTTPStatus.BAD_REQUEST),
                )
            read_only_opt = val
            continue
        if tok in ("rprivate", "private", "rshared", "shared", "rslave", "slave"):
            prev_prop = bind_opt.get("propagation")
            if prev_prop is not None and prev_prop != tok:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "卷挂载模式不能同时指定多个冲突的 propagation 选项",
                    int(HTTPStatus.BAD_REQUEST),
                )
            bind_opt["propagation"] = tok
            continue
        if tok in ("z", "Z"):
            prev_sel = bind_opt.get("selinux")
            if prev_sel is not None and prev_sel != tok:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "卷挂载模式不能同时指定 z 与 Z SELinux 选项",
                    int(HTTPStatus.BAD_REQUEST),
                )
            bind_opt["selinux"] = tok
            continue
        if tok in ("cached", "delegated", "consistent"):
            if consistency_opt is not None and consistency_opt != tok:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "卷挂载模式不能同时指定多个冲突的 consistency 选项",
                    int(HTTPStatus.BAD_REQUEST),
                )
            consistency_opt = tok
    return read_only_opt, bind_opt, consistency_opt


def _audit_and_rewrite_service_volume(
    vol_entry: Any,
    declared_named_volumes: set[str],
    sandbox: DataPoolSandbox,
    pending_host_dirs: list[str],
    *,
    svc_name: str = "service",
    allow_host_privilege: bool = False,
    findings: _HostPrivilegeFindingsCollector | None = None,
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
        raw_mode_spec = parts[2].strip() if len(parts) == 3 else ""
        if not dst_spec.startswith("/"):
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "容器内挂载目标路径必须以 / 开头",
                int(HTTPStatus.BAD_REQUEST),
            )
        mode_tokens: list[str] = []
        if raw_mode_spec:
            mode_tokens = [tok.strip() for tok in raw_mode_spec.split(",") if tok.strip()]
            if allow_host_privilege:
                if not mode_tokens or any(tok not in ALLOWED_HOST_PRIVILEGE_BIND_MODES for tok in mode_tokens):
                    raise SecurityBoundaryError(
                        "INVALID_VOLUME_SPEC",
                        f"卷挂载模式参数无效: {raw_mode_spec}",
                        int(HTTPStatus.BAD_REQUEST),
                    )
            else:
                if raw_mode_spec not in ("ro", "rw"):
                    raise SecurityBoundaryError(
                        "INVALID_VOLUME_SPEC",
                        "卷挂载读写模式仅允许 ro 或 rw",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                mode_tokens = [raw_mode_spec]
        mode_suffix = f":{','.join(mode_tokens)}" if mode_tokens else ""

        if NAMED_VOLUME_RE.fullmatch(src_spec) and src_spec in declared_named_volumes:
            return f"{src_spec}:{dst_spec}{mode_suffix}"

        if "nocopy" in mode_tokens:
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "宿主机绑定挂载不支持 nocopy 选项（仅适用于命名卷）",
                int(HTTPStatus.BAD_REQUEST),
            )

        unescaped_src = _unescape_compose_dollars(src_spec)
        try:
            norm_logical, host_resolved = sandbox.normalize_logical_and_host_path(unescaped_src)
        except SecurityBoundaryError as exc:
            resolved_paths: set[str] = set()
            norm_host = _assert_not_protected_host_path(
                unescaped_src,
                sandbox,
                allow_host_privilege=allow_host_privilege,
                resolved_paths=resolved_paths,
            )
            if not allow_host_privilege:
                raise SecurityBoundaryError(
                    "SYSTEM_MOUNT_DENIED",
                    f"禁止挂载机主外挂数据池之外的宿主机路径: {exc.message}",
                ) from exc
            read_only_opt, bind_opt, consistency_opt = _parse_short_bind_mode_tokens(mode_tokens)
            out_host_bind: dict[str, Any] = {
                "type": "bind",
                "source": _escape_compose_dollars(norm_host),
                "target": dst_spec,
                "bind": bind_opt,
            }
            if read_only_opt is not None:
                out_host_bind["read_only"] = read_only_opt
            if consistency_opt is not None:
                out_host_bind["consistency"] = consistency_opt
            if findings is not None:
                note = next((note for p in sorted(resolved_paths | {norm_host}) if (note := _protected_parent_exposure_note(p))), "")
                findings.add(
                    "host_bind_mounts",
                    f"{svc_name}: {norm_host} -> {dst_spec}{mode_suffix}{note}",
                    high_risk=any(_is_high_risk_host_mount(
                        path,
                        mode_tokens=mode_tokens,
                        owner_id=sandbox.owner_id,
                    ) for path in resolved_paths | {norm_host}),
                )
            return out_host_bind

        if not host_resolved.is_file():
            pending_host_dirs.append(norm_logical)
        if findings is not None and HOST_AFFECTING_BIND_MODES.intersection(mode_tokens):
            findings.add("host_bind_mounts", f"{svc_name}: {norm_logical} -> {dst_spec}{mode_suffix}", high_risk=True)
        read_only_opt, bind_opt, consistency_opt = _parse_short_bind_mode_tokens(mode_tokens)
        result = {"type": "bind", "source": _escape_compose_dollars(host_resolved.as_posix()),
                  "target": dst_spec, "bind": bind_opt}
        if read_only_opt is not None:
            result["read_only"] = read_only_opt
        if consistency_opt is not None:
            result["consistency"] = consistency_opt
        return result

    if isinstance(vol_entry, dict):
        allowed_vol_keys = (
            {"type", "source", "target", "read_only", "bind", "volume", "consistency"}
            if allow_host_privilege
            else {"type", "source", "target", "read_only"}
        )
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
        consistency_val: str | None = None
        if allow_host_privilege and "consistency" in vol_entry and vol_entry["consistency"] is not None:
            raw_cons = vol_entry["consistency"]
            if not isinstance(raw_cons, str) or raw_cons.strip().lower() not in (
                "consistent",
                "cached",
                "delegated",
            ):
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "volumes[].consistency 仅支持 consistent、cached 或 delegated",
                    int(HTTPStatus.BAD_REQUEST),
                )
            consistency_val = raw_cons.strip().lower()
        if v_type == "tmpfs":
            if "source" in vol_entry and vol_entry["source"] not in (None, ""):
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "tmpfs 挂载不允许指定宿主机 source",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if consistency_val is not None:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "tmpfs 挂载不支持 consistency 属性",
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
            if consistency_val is not None:
                out_v["consistency"] = consistency_val
            if allow_host_privilege and isinstance(vol_entry.get("volume"), dict):
                _assert_no_control_chars(vol_entry["volume"], field_name="volumes[].volume")
                out_v["volume"] = dict(vol_entry["volume"])
            return out_v
        if v_type not in ("bind", "volume"):
            raise SecurityBoundaryError("SYSTEM_MOUNT_DENIED", f"禁止使用挂载类型 {v_type}")

        bind_tokens: list[str] = []
        clean_bind_opt: dict[str, Any] | None = None
        if allow_host_privilege and "bind" in vol_entry and vol_entry["bind"] is not None:
            raw_bind_opt = vol_entry["bind"]
            if not isinstance(raw_bind_opt, dict):
                raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "volumes[].bind 必须为对象", int(HTTPStatus.BAD_REQUEST))
            bad_bk = set(raw_bind_opt.keys()) - {"propagation", "selinux", "create_host_path"}
            if bad_bk:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    f"volumes[].bind 包含不支持字段: {', '.join(sorted(bad_bk))}",
                    int(HTTPStatus.BAD_REQUEST),
                )
            clean_bind_opt = {}
            if "propagation" in raw_bind_opt and raw_bind_opt["propagation"] is not None:
                prop = str(raw_bind_opt["propagation"]).strip().lower()
                if prop not in ("rprivate", "private", "rshared", "shared", "rslave", "slave"):
                    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "volumes[].bind.propagation 非法", int(HTTPStatus.BAD_REQUEST))
                clean_bind_opt["propagation"] = prop
                bind_tokens.append(prop)
            if "selinux" in raw_bind_opt and raw_bind_opt["selinux"] is not None:
                raw_sel = raw_bind_opt["selinux"]
                if not isinstance(raw_sel, str) or raw_sel.strip() not in ("z", "Z"):
                    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "volumes[].bind.selinux 仅允许 z 或 Z", int(HTTPStatus.BAD_REQUEST))
                clean_bind_opt["selinux"] = raw_sel.strip()
                bind_tokens.append(raw_sel.strip())
            if "create_host_path" in raw_bind_opt:
                clean_bind_opt["create_host_path"] = _parse_strict_yaml_bool(
                    raw_bind_opt["create_host_path"],
                    field_name="volumes[].bind.create_host_path",
                )

        unescaped_src = _unescape_compose_dollars(src_raw)
        try:
            norm_logical, host_resolved = sandbox.normalize_logical_and_host_path(unescaped_src)
        except SecurityBoundaryError as exc:
            resolved_paths: set[str] = set()
            norm_host = _assert_not_protected_host_path(
                unescaped_src,
                sandbox,
                allow_host_privilege=allow_host_privilege,
                resolved_paths=resolved_paths,
            )
            if not allow_host_privilege:
                raise SecurityBoundaryError(
                    "SYSTEM_MOUNT_DENIED",
                    f"禁止挂载机主外挂数据池之外的宿主机路径: {exc.message}",
                ) from exc
            if clean_bind_opt is not None and clean_bind_opt.get("create_host_path") is True:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "数据池之外的宿主机挂载禁止启用 bind.create_host_path=true，请先在宿主机手动准备目标路径",
                    int(HTTPStatus.BAD_REQUEST),
                )
            bind_out = dict(clean_bind_opt) if clean_bind_opt is not None else {}
            bind_out["create_host_path"] = False
            out_host_bind: dict[str, Any] = {
                "type": "bind",
                "source": _escape_compose_dollars(norm_host),
                "target": target,
                "bind": bind_out,
            }
            if "read_only" in vol_entry:
                out_host_bind["read_only"] = _parse_strict_yaml_bool(
                    vol_entry["read_only"],
                    field_name="volumes[].read_only",
                )
            if consistency_val is not None:
                out_host_bind["consistency"] = consistency_val
            if findings is not None:
                options = (["ro"] if out_host_bind.get("read_only") else []) + bind_tokens
                mode_tag = ":" + ",".join(options) if options else ""
                note = next((note for p in sorted(resolved_paths | {norm_host}) if (note := _protected_parent_exposure_note(p))), "")
                findings.add(
                    "host_bind_mounts",
                    f"{svc_name}: {norm_host} -> {target}{mode_tag}{note}",
                    high_risk=any(_is_high_risk_host_mount(
                        path,
                        mode_tokens=bind_tokens,
                        owner_id=sandbox.owner_id,
                    ) for path in resolved_paths | {norm_host}),
                )
            return out_host_bind

        if (clean_bind_opt is None or clean_bind_opt.get("create_host_path") is not False) and not host_resolved.is_file():
            pending_host_dirs.append(norm_logical)
        if findings is not None and HOST_AFFECTING_BIND_MODES.intersection(bind_tokens):
            findings.add("host_bind_mounts", f"{svc_name}: {norm_logical} -> {target}:{','.join(bind_tokens)}", high_risk=True)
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
        out_bind["bind"] = {**(clean_bind_opt or {}), "create_host_path": False}
        if consistency_val is not None:
            out_bind["consistency"] = consistency_val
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


COMPOSE_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
COMPOSE_SECRET_KEY_RE = re.compile(
    r"(?:^|_)(?:PASS|PASSWORD|PASSWD|SECRET|TOKEN|KEY|APIKEY|CREDENTIAL|AUTH|PRIVATE|CERT|COOKIE|DSN)(?:$|_)",
    re.IGNORECASE,
)
MAX_COMPOSE_ENV_ENTRIES = 256
MAX_COMPOSE_ENV_VALUE_LEN = 8192
COMPOSE_ACTION_ALLOWED = frozenset({"start", "stop", "restart"})


def is_compose_secret_key(key: str) -> bool:
    return bool(COMPOSE_SECRET_KEY_RE.search(key or ""))


def validate_compose_env_map(
    raw_env: Any,
    *,
    existing_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Validate stack-scoped .env entries supplied via dict or [{key, value, keepExisting?}] list."""
    if raw_env is None:
        return dict(existing_env or {})
    clean: dict[str, str] = {}
    if isinstance(raw_env, dict):
        items: list[tuple[Any, Any, bool]] = [(k, v, False) for k, v in raw_env.items()]
    elif isinstance(raw_env, list):
        items = []
        for idx, row in enumerate(raw_env):
            if not isinstance(row, dict):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_ENV",
                    f"环境变量列表第 {idx + 1} 项必须为对象",
                    int(HTTPStatus.BAD_REQUEST),
                )
            items.append((row.get("key"), row.get("value"), bool(row.get("keepExisting"))))
    else:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_ENV",
            "env 字段必须为键值对象或变量项列表",
            int(HTTPStatus.BAD_REQUEST),
        )

    if len(items) > MAX_COMPOSE_ENV_ENTRIES:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_ENV",
            f"单个编排栈最多支持 {MAX_COMPOSE_ENV_ENTRIES} 个 .env 环境变量",
            int(HTTPStatus.BAD_REQUEST),
        )

    prior = existing_env or {}
    for raw_key, raw_val, keep_existing in items:
        if not isinstance(raw_key, str) or not COMPOSE_ENV_KEY_RE.fullmatch(raw_key.strip()):
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_ENV",
                f"非法环境变量名称: {raw_key!r}（仅允许字母/下划线开头及字母/数字/下划线）",
                int(HTTPStatus.BAD_REQUEST),
            )
        key = raw_key.strip()
        if keep_existing and key in prior:
            val_str = prior[key]
        else:
            if raw_val is None:
                val_str = ""
            elif isinstance(raw_val, bool):
                val_str = "true" if raw_val else "false"
            elif isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                if isinstance(raw_val, float) and not math.isfinite(raw_val):
                    raise SecurityBoundaryError(
                        "INVALID_COMPOSE_ENV",
                        f"环境变量 {key} 的值必须为有限标量",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                val_str = str(raw_val)
            elif isinstance(raw_val, str):
                val_str = raw_val
            else:
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_ENV",
                    f"环境变量 {key} 的值必须为字符串或标量",
                    int(HTTPStatus.BAD_REQUEST),
                )
        if "\x00" in val_str or "\r" in val_str or "\n" in val_str:
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_ENV",
                f"环境变量 {key} 不允许包含换行符或空字节",
                int(HTTPStatus.BAD_REQUEST),
            )
        if len(val_str) > MAX_COMPOSE_ENV_VALUE_LEN:
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_ENV",
                f"环境变量 {key} 的长度超出上限（{MAX_COMPOSE_ENV_VALUE_LEN} 字符）",
                int(HTTPStatus.BAD_REQUEST),
            )
        clean[key] = val_str
    return clean


def serialize_compose_env(env_map: dict[str, str]) -> bytes:
    """Serialize stack-scoped .env map to deterministic private KEY=VALUE lines."""
    lines: list[str] = []
    for key in sorted(env_map.keys()):
        val = env_map[key]
        if (
            val == ""
            or val != val.strip()
            or any(ch in val for ch in ('"', "'", "\\", "#", " ", "\t", "$"))
        ):
            encoded = json.dumps(val, ensure_ascii=False)
        else:
            encoded = val
        lines.append(f"{key}={encoded}")
    return ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")


def parse_compose_env_text(raw_text: str) -> dict[str, str]:
    """Parse stack-scoped private .env text strictly without consulting host environment."""
    result: dict[str, str] = {}
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            continue
        raw_key, raw_val = stripped.split("=", 1)
        key = raw_key.strip()
        if not COMPOSE_ENV_KEY_RE.fullmatch(key):
            continue
        val_part = raw_val.strip()
        if len(val_part) >= 2 and val_part[0] == '"' and val_part[-1] == '"':
            try:
                parsed = json.loads(val_part)
                if isinstance(parsed, str):
                    val_part = parsed
            except ValueError:
                val_part = val_part[1:-1]
        elif len(val_part) >= 2 and val_part[0] == "'" and val_part[-1] == "'":
            val_part = val_part[1:-1]
        if "\x00" in val_part or "\r" in val_part or "\n" in val_part:
            continue
        result[key] = val_part
    return result


def read_compose_env_file(env_path: Path) -> dict[str, str]:
    if env_path.is_symlink():
        raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈 .env 文件禁止为符号链接")
    if not env_path.is_file():
        return {}
    try:
        raw = env_path.read_text(encoding="utf-8")
    except OSError:
        return {}
    return parse_compose_env_text(raw)


def format_compose_env_entries(env_map: dict[str, str], *, reveal: bool = False) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for key in sorted(env_map.keys()):
        val = env_map[key]
        secret = is_compose_secret_key(key)
        masked = bool(secret and not reveal)
        entries.append(
            {
                "key": key,
                "value": "" if masked else val,
                "secret": secret,
                "masked": masked,
            }
        )
    return entries


def _resolve_compose_string_vars(text: str, env_vars: dict[str, str], path: str) -> str:
    """Resolve ${VAR}, ${VAR:-default}, ${VAR-default}, and $$ strictly from stack env_vars."""
    if "$" not in text:
        return text
    out: list[str] = []
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch != "$":
            out.append(ch)
            idx += 1
            continue
        if idx + 1 >= length:
            raise SecurityBoundaryError(
                "COMPOSE_INTERPOLATION_DENIED",
                f"编排字段 ({path}) 包含未转义的 $ 符号；如需字面量 $ 请使用 $$ 转义",
                int(HTTPStatus.BAD_REQUEST),
            )
        nxt = text[idx + 1]
        if nxt == "$":
            out.append("$")
            idx += 2
            continue
        if nxt != "{":
            raise SecurityBoundaryError(
                "COMPOSE_INTERPOLATION_DENIED",
                f"编排字段 ({path}) 仅支持 ${{VAR}} 或 ${{VAR:-default}} 形式引用栈内 .env 变量，禁止裸 $VAR 语法",
                int(HTTPStatus.BAD_REQUEST),
            )
        close_idx = text.find("}", idx + 2)
        if close_idx == -1:
            raise SecurityBoundaryError(
                "COMPOSE_INTERPOLATION_DENIED",
                f"编排字段 ({path}) 包含未闭合的变量插值表达式",
                int(HTTPStatus.BAD_REQUEST),
            )
        expr = text[idx + 2 : close_idx]
        if not expr:
            raise SecurityBoundaryError(
                "COMPOSE_INTERPOLATION_DENIED",
                f"编排字段 ({path}) 包含空的变量插值表达式 ${{}}",
                int(HTTPStatus.BAD_REQUEST),
            )
        if ":-" in expr:
            var_name, default_val = expr.split(":-", 1)
            mode = "default_if_empty"
        elif "-" in expr and not any(op in expr.split("-", 1)[0] for op in (":", "?", "+")):
            var_name, default_val = expr.split("-", 1)
            mode = "default_if_unset"
        else:
            var_name, default_val = expr, None
            mode = "required"

        if not COMPOSE_ENV_KEY_RE.fullmatch(var_name):
            raise SecurityBoundaryError(
                "COMPOSE_INTERPOLATION_DENIED",
                f"编排字段 ({path}) 包含不支持或非法的变量插值语法 ${{{expr}}}",
                int(HTTPStatus.BAD_REQUEST),
            )
        if default_val is not None and "$" in default_val:
            raise SecurityBoundaryError(
                "COMPOSE_INTERPOLATION_DENIED",
                f"编排字段 ({path}) 的默认值中禁止嵌套变量插值",
                int(HTTPStatus.BAD_REQUEST),
            )

        if mode == "required":
            if var_name not in env_vars:
                raise SecurityBoundaryError(
                    "COMPOSE_INTERPOLATION_DENIED",
                    f"编排字段 ({path}) 引用了未定义的变量 ${{{var_name}}}，请在当前编排栈的 .env 变量中配置（禁止读取宿主机环境变量）",
                    int(HTTPStatus.BAD_REQUEST),
                )
            resolved = env_vars[var_name]
        elif mode == "default_if_empty":
            val = env_vars.get(var_name)
            resolved = val if (val is not None and val != "") else (default_val or "")
        else:
            resolved = env_vars[var_name] if var_name in env_vars else (default_val or "")

        out.append(resolved)
        idx = close_idx + 1
    return "".join(out)


def _resolve_compose_env_interpolation(
    node: Any,
    env_vars: dict[str, str],
    path: str = "$",
    depth: int = 0,
) -> Any:
    """Recursively resolve ${VAR} and ${VAR:-default} strictly against stack env_vars before auditing."""
    if depth > 64 or (isinstance(node, float) and not math.isfinite(node)):
        raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "Compose 超出嵌套上限或含有非有限数值", 400)
    if isinstance(node, str):
        return _resolve_compose_string_vars(node, env_vars, path)
    if isinstance(node, list):
        return [
            _resolve_compose_env_interpolation(item, env_vars, f"{path}[{idx}]", depth + 1)
            for idx, item in enumerate(node)
        ]
    if isinstance(node, dict):
        resolved_dict: dict[Any, Any] = {}
        for key, val in node.items():
            key_str = str(key)
            resolved_key = _resolve_compose_string_vars(key_str, env_vars, f"{path}.<key>")
            resolved_dict[resolved_key] = _resolve_compose_env_interpolation(
                val, env_vars, f"{path}.{resolved_key}", depth + 1
            )
        return resolved_dict
    return node


def _escape_compose_dollars(node: Any) -> Any:
    """Escape literal '$' as '$$' in canonical compose.yaml so Docker Compose CLI never reads host env."""
    if isinstance(node, str):
        return node.replace("$", "$$") if "$" in node else node
    if isinstance(node, list):
        return [_escape_compose_dollars(item) for item in node]
    if isinstance(node, dict):
        return {
            (k.replace("$", "$$") if isinstance(k, str) and "$" in k else k): _escape_compose_dollars(v)
            for k, v in node.items()
        }
    return node


def _reject_compose_interpolation(node: Any, path: str = "$", depth: int = 0) -> None:
    """Reject unescaped Docker Compose `$VAR` / `${...}` interpolation while allowing `$$` literal escapes."""
    if depth > 64 or (isinstance(node, float) and not math.isfinite(node)):
        raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "Compose 超出嵌套上限或含有非有限数值", 400)
    if isinstance(node, str):
        if "$" in node.replace("$$", ""):
            raise SecurityBoundaryError(
                "COMPOSE_INTERPOLATION_DENIED",
                f"安全基线禁止在 Compose 编排字段 ({path}) 中使用环境变量插值 ($VAR / ${{...}})；如需字面量 $ 请使用 $$ 转义",
            )
        return
    if isinstance(node, list):
        for idx, item in enumerate(node):
            _reject_compose_interpolation(item, f"{path}[{idx}]", depth + 1)
        return
    if isinstance(node, dict):
        for key, val in node.items():
            key_str = str(key)
            _reject_compose_interpolation(key_str, f"{path}.<key>")
            _reject_compose_interpolation(val, f"{path}.{key_str}", depth + 1)


def _audit_compose_top_volumes(
    top_vols: Any,
    *,
    effective_stack: str,
    sandbox: DataPoolSandbox,
    pending_host_dirs: list[str],
    declared_named_volumes: set[str],
    allow_host_privilege: bool,
    findings: _HostPrivilegeFindingsCollector,
) -> dict[str, Any]:
    if not isinstance(top_vols, dict):
        raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "顶层 volumes 必须为映射对象", int(HTTPStatus.BAD_REQUEST))
    clean_top_vols: dict[str, Any] = {}
    for v_name, v_cfg in top_vols.items():
        if not NAMED_VOLUME_RE.fullmatch(str(v_name)):
            raise SecurityBoundaryError("INVALID_VOLUME_SPEC", f"命名卷名称非法: {v_name}", int(HTTPStatus.BAD_REQUEST))
        clean_v_cfg: dict[str, Any] = {}
        user_labels: dict[str, str] = {}
        is_external = False
        has_custom_name = False
        if v_cfg is not None:
            if not isinstance(v_cfg, dict):
                raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "命名卷配置必须为空或对象", int(HTTPStatus.BAD_REQUEST))
            raw_ext = v_cfg.get("external")
            if raw_ext is not None:
                is_external = _parse_strict_yaml_bool(raw_ext, field_name=f"volumes.{v_name}.external")
            if is_external and not allow_host_privilege:
                raise SecurityBoundaryError(
                    "EXTERNAL_VOLUME_DENIED",
                    f"禁止挂载外部已有 Docker 命名卷 ({v_name})",
                )
            if "name" in v_cfg and v_cfg["name"] is not None:
                if not allow_host_privilege:
                    raise SecurityBoundaryError(
                        "EXTERNAL_VOLUME_DENIED",
                        f"禁止为命名卷 ({v_name}) 指定全局卷名，防止跨编排栈越权引用已有卷",
                    )
                raw_vname = v_cfg["name"]
                if not isinstance(raw_vname, str) or not NAMED_VOLUME_RE.fullmatch(raw_vname.strip()):
                    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", f"命名卷 {v_name}.name 格式非法", int(HTTPStatus.BAD_REQUEST))
                has_custom_name = True
                clean_v_cfg["name"] = raw_vname.strip()
            allowed_v_keys = (
                {"driver", "driver_opts", "labels", "external", "name"}
                if allow_host_privilege
                else {"driver", "driver_opts", "labels", "external"}
            )
            unknown_vol_keys = set(v_cfg.keys()) - allowed_v_keys
            if unknown_vol_keys:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    f"命名卷 {v_name} 包含不允许的配置项: {', '.join(sorted(unknown_vol_keys))}",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if is_external:
                clean_v_cfg["external"] = True
                findings.add(
                    "external_resources",
                    f"volumes.{v_name}: external=true"
                    + (f" (name={clean_v_cfg['name']})" if has_custom_name else ""),
                    high_risk=False,
                )
            elif has_custom_name:
                findings.add(
                    "external_resources",
                    f"volumes.{v_name}: 全局卷名 {clean_v_cfg['name']}",
                    high_risk=False,
                )

            if "driver" in v_cfg and v_cfg["driver"] is not None:
                if not isinstance(v_cfg["driver"], str) or not v_cfg["driver"].strip():
                    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", f"命名卷 {v_name} 的 driver 格式非法", int(HTTPStatus.BAD_REQUEST))
                drv = v_cfg["driver"].strip().lower()
                if drv != "local":
                    if not allow_host_privilege:
                        raise SecurityBoundaryError(
                            "INVALID_VOLUME_SPEC",
                            f"命名卷 {v_name} 仅允许使用 local 驱动",
                        )
                    _assert_no_control_chars(drv, field_name=f"volumes.{v_name}.driver")
                    findings.add("external_resources", f"volumes.{v_name}: driver={drv}", high_risk=False)
                clean_v_cfg["driver"] = drv

            # Block host-path smuggling via local volume `driver_opts: {o: bind, device: /etc}`
            drv_opts = v_cfg.get("driver_opts")
            if drv_opts is not None:
                if not isinstance(drv_opts, dict):
                    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "driver_opts 必须为映射对象", int(HTTPStatus.BAD_REQUEST))
                unknown_opt_keys = set(drv_opts.keys()) - {"type", "o", "device"}
                if unknown_opt_keys:
                    if not allow_host_privilege:
                        raise SecurityBoundaryError(
                            "SYSTEM_MOUNT_DENIED",
                            f"命名卷 {v_name} 包含不允许的 driver_opts 参数",
                        )
                    _assert_no_control_chars(drv_opts, field_name=f"volumes.{v_name}.driver_opts")
                    findings.add(
                        "external_resources",
                        f"volumes.{v_name}: driver_opts={','.join(sorted(str(k) for k in drv_opts))}",
                        high_risk=False,
                    )
                if drv_opts and (not unknown_opt_keys or allow_host_privilege):
                    opt_type = drv_opts.get("type")
                    if opt_type is not None and (
                        not isinstance(opt_type, str) or opt_type.strip().lower() != "none"
                    ):
                        if not allow_host_privilege:
                            raise SecurityBoundaryError(
                                "SYSTEM_MOUNT_DENIED",
                                "命名卷 driver_opts.type 仅允许为 none",
                            )
                        _assert_no_control_chars(opt_type, field_name=f"volumes.{v_name}.driver_opts.type")
                        findings.add(
                            "external_resources",
                            f"volumes.{v_name}.driver_opts.type={opt_type}",
                            high_risk=False,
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
                        non_std_o = not norm_o_tokens or "bind" not in norm_o_tokens or any(
                            tok not in ("bind", "ro", "rw") for tok in norm_o_tokens
                        )
                        if non_std_o:
                            if not allow_host_privilege:
                                raise SecurityBoundaryError(
                                    "SYSTEM_MOUNT_DENIED",
                                    "命名卷 driver_opts.o 仅允许安全的 bind / ro / rw 挂载参数",
                                )
                            findings.add(
                                "external_resources",
                                f"volumes.{v_name}.driver_opts.o={','.join(norm_o_tokens)}",
                                high_risk=False,
                            )
                    raw_dev = drv_opts.get("device")
                    if raw_dev is not None or not allow_host_privilege:
                        if not isinstance(raw_dev, str) or not raw_dev.strip():
                            raise SecurityBoundaryError(
                                "SYSTEM_MOUNT_DENIED",
                                "禁止声明未限定合法数据池 device 路径的 driver_opts",
                            )
                        unescaped_dev = _unescape_compose_dollars(raw_dev)
                        try:
                            norm_dev, host_dev = sandbox.normalize_logical_and_host_path(unescaped_dev)
                            pending_host_dirs.append(norm_dev)
                            clean_drv_opts: dict[str, Any] = {
                                **({k: str(v) for k, v in drv_opts.items() if k not in ("device",)} if allow_host_privilege else {}),
                                "device": _escape_compose_dollars(host_dev.as_posix()),
                            }
                        except SecurityBoundaryError as exc:
                            resolved_paths: set[str] = set()
                            norm_dev_host = _assert_not_protected_host_path(
                                unescaped_dev,
                                sandbox,
                                allow_host_privilege=allow_host_privilege,
                                resolved_paths=resolved_paths,
                            )
                            if not allow_host_privilege:
                                raise SecurityBoundaryError(
                                    "SYSTEM_MOUNT_DENIED",
                                    "禁止通过命名卷 driver_opts 绑定数据池之外的宿主机目录",
                                ) from exc
                            note = next((note for p in sorted(resolved_paths | {norm_dev_host}) if (note := _protected_parent_exposure_note(p))), "")
                            findings.add(
                                "host_bind_mounts",
                                f"volumes.{v_name}.driver_opts.device: {norm_dev_host}{note}",
                                high_risk=any(_is_high_risk_host_mount(
                                    path,
                                    owner_id=sandbox.owner_id,
                                ) for path in resolved_paths | {norm_dev_host}),
                            )
                            clean_drv_opts = {
                                **{k: str(v) for k, v in drv_opts.items()},
                                "device": _escape_compose_dollars(norm_dev_host),
                            }
                        if not allow_host_privilege:
                            if opt_type is not None:
                                clean_drv_opts["type"] = "none"
                            if norm_o_tokens is not None:
                                clean_drv_opts["o"] = ",".join(norm_o_tokens)
                        clean_v_cfg["driver_opts"] = clean_drv_opts
                    else:
                        _assert_no_control_chars(drv_opts, field_name=f"volumes.{v_name}.driver_opts")
                        findings.add("external_resources", f"volumes.{v_name}: driver_opts 未指定数据池 device")
                        clean_v_cfg["driver_opts"] = dict(drv_opts)

            raw_labels = v_cfg.get("labels")
            if raw_labels is not None:
                if not isinstance(raw_labels, dict):
                    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "命名卷 labels 必须为映射对象", int(HTTPStatus.BAD_REQUEST))
                for lk, lv in raw_labels.items():
                    lk_str = str(lk)
                    if not lk_str.startswith("io.xiaomi.pluginhub."):
                        user_labels[lk_str] = str(lv)

        if not is_external and not has_custom_name:
            clean_v_cfg["name"] = f"xmhub_{effective_stack}_{v_name}"
            clean_v_cfg["labels"] = {
                **user_labels,
                "io.xiaomi.pluginhub.managed": "true",
                "io.xiaomi.pluginhub.stack": effective_stack,
                "io.xiaomi.pluginhub.owner": sandbox.owner_id,
            }
        elif user_labels and not is_external:
            clean_v_cfg["labels"] = user_labels
        declared_named_volumes.add(v_name)
        clean_top_vols[v_name] = clean_v_cfg
    return clean_top_vols


def _audit_compose_top_networks(
    top_nets: Any,
    *,
    allow_host_privilege: bool,
    findings: _HostPrivilegeFindingsCollector,
) -> dict[str, Any]:
    if not isinstance(top_nets, dict):
        raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "顶层 networks 必须为映射对象", int(HTTPStatus.BAD_REQUEST))
    clean_top_nets: dict[str, Any] = {}
    for n_name, n_cfg in top_nets.items():
        if not NAMED_VOLUME_RE.fullmatch(str(n_name)):
            raise SecurityBoundaryError("INVALID_COMPOSE_YAML", f"网络名称非法: {n_name}", int(HTTPStatus.BAD_REQUEST))
        if n_cfg is None:
            clean_top_nets[n_name] = {}
            continue
        if not isinstance(n_cfg, dict):
            raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "网络配置必须为空或对象", int(HTTPStatus.BAD_REQUEST))

        is_external = False
        if "external" in n_cfg and n_cfg["external"] is not None:
            is_external = _parse_strict_yaml_bool(n_cfg["external"], field_name=f"networks.{n_name}.external")
        if is_external and not allow_host_privilege:
            raise SecurityBoundaryError("HOST_NAMESPACE_DENIED", f"禁止引用外部已有 Docker 网络 ({n_name})")

        has_custom_name = "name" in n_cfg and n_cfg["name"] is not None
        if has_custom_name and not allow_host_privilege:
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
        if allow_host_privilege:
            allowed_net_keys |= {"name"}
        unknown_net_keys = set(n_cfg.keys()) - allowed_net_keys
        if unknown_net_keys:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_FIELD",
                f"网络 {n_name} 包含不允许的配置项: {', '.join(sorted(unknown_net_keys))}",
                int(HTTPStatus.BAD_REQUEST),
            )
        clean_net = dict(n_cfg)
        _assert_no_control_chars(clean_net, field_name=f"networks.{n_name}")

        if is_external:
            clean_net["external"] = True
            findings.add(
                "external_resources",
                f"networks.{n_name}: external=true"
                + (f" (name={clean_net['name']})" if has_custom_name else ""),
                high_risk=str(clean_net.get("name") or "").strip().lower() == "host",
            )
        else:
            clean_net.pop("external", None)
            if has_custom_name:
                findings.add(
                    "external_resources",
                    f"networks.{n_name}: 全局网络名 {clean_net['name']}",
                    high_risk=str(clean_net.get("name") or "").strip().lower() == "host",
                )

        if "driver" in clean_net and clean_net["driver"] is not None:
            if not isinstance(clean_net["driver"], str):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"网络 {n_name} 的 driver 必须为字符串",
                    int(HTTPStatus.BAD_REQUEST),
                )
            net_drv = clean_net["driver"].strip().lower()
            allowed_drivers = (
                ALLOWED_HOST_PRIVILEGE_NET_DRIVERS if allow_host_privilege else frozenset({"bridge", "none"})
            )
            if net_drv not in allowed_drivers:
                raise SecurityBoundaryError(
                    "HOST_NAMESPACE_DENIED",
                    f"安全基线禁止在 networks 中声明 {net_drv or '(空)'} 网络驱动",
                )
            if net_drv not in ("bridge", "none"):
                findings.add(
                    "external_resources",
                    f"networks.{n_name}: driver={net_drv}",
                    high_risk=(net_drv == "host"),
                )
            clean_net["driver"] = net_drv

        if "driver_opts" in clean_net and clean_net["driver_opts"] is not None:
            if not isinstance(clean_net["driver_opts"], dict):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"网络 {n_name} 的 driver_opts 必须为映射对象",
                    int(HTTPStatus.BAD_REQUEST),
                )
            for opt_k, opt_v in clean_net["driver_opts"].items():
                k_low = str(opt_k).strip().lower()
                if k_low in ("parent", "com.docker.network.bridge.host_binding_ipv4"):
                    if not allow_host_privilege:
                        raise SecurityBoundaryError(
                            "HOST_NAMESPACE_DENIED",
                            f"安全基线禁止在网络 driver_opts 中配置宿主机绑定参数 ({opt_k})",
                        )
                    findings.add(
                        "external_resources",
                        f"networks.{n_name}.driver_opts: {opt_k}={opt_v}",
                        high_risk=False,
                    )
        clean_top_nets[n_name] = clean_net
    return clean_top_nets


def _audit_service_host_privilege_fields(
    svc_name: str,
    svc_cfg: dict[str, Any],
    *,
    sandbox: DataPoolSandbox,
    allow_host_privilege: bool,
    findings: _HostPrivilegeFindingsCollector,
    container_refs: list[str],
) -> tuple[bool | None, list[str] | None, list[str] | None]:
    priv_enabled: bool | None = None
    if "privileged" in svc_cfg and svc_cfg.get("privileged") is not None:
        priv_val = svc_cfg.get("privileged")
        if isinstance(priv_val, str) and priv_val.strip() in ("0", "1"):
            priv_val = priv_val.strip() == "1"
        if _parse_strict_yaml_bool(priv_val, field_name=f"{svc_name}.privileged"):
            if not allow_host_privilege:
                raise SecurityBoundaryError(
                    "PRIVILEGED_CONTAINER_DENIED",
                    "安全基线禁止部署 privileged: true 特权容器",
                )
            priv_enabled = True
            findings.add("privileged", f"{svc_name}: privileged: true", high_risk=True)

    for ns_key in ("network_mode", "pid", "ipc", "uts", "userns_mode"):
        if ns_key in svc_cfg:
            raw_ns = svc_cfg.get(ns_key)
            if not isinstance(raw_ns, str) or any(ord(c) < 32 or ord(c) == 127 for c in raw_ns):
                raise SecurityBoundaryError("HOST_NAMESPACE_DENIED", f"{ns_key} 参数格式无效")
            ns_val = raw_ns.strip().lower()
            if not allow_host_privilege:
                if ns_val == "host" or ns_val.startswith("host:") or ns_val.startswith("container:"):
                    raise SecurityBoundaryError(
                        "HOST_NAMESPACE_DENIED",
                        f"安全基线禁止容器配置 {ns_key}: {ns_val}",
                    )
                raise SecurityBoundaryError(
                    "HOST_NAMESPACE_DENIED",
                    f"安全基线禁止自定义命名空间模式 ({ns_key})",
                )
            if not ns_val:
                raise SecurityBoundaryError("INVALID_COMPOSE_YAML", f"{svc_name}.{ns_key} 不能为空", int(HTTPStatus.BAD_REQUEST))
            if ns_val.startswith("container:"):
                target_ctr = ns_val.split(":", 1)[1].strip()
                container_refs.append(target_ctr)
                if is_protected_container_name(target_ctr):
                    raise SecurityBoundaryError(
                        "PROTECTED_CONTAINER",
                        "禁止加入受保护系统核心容器 miot_central 的命名空间",
                    )
            if not (ns_key == "network_mode" and ns_val in ("bridge", "none", "default")):
                is_high = ns_val == "host" or ns_val.startswith("host:") or ns_val.startswith("container:") or ns_key != "network_mode"
                findings.add("host_namespace", f"{svc_name}: {ns_key}: {raw_ns.strip()}", high_risk=is_high)

    if "devices" in svc_cfg:
        if not allow_host_privilege:
            raise SecurityBoundaryError(
                "HOST_DEVICE_DENIED",
                "安全基线禁止直接透传宿主机硬件设备节点 (devices)",
            )
        raw_devs = svc_cfg.get("devices")
        if not isinstance(raw_devs, list) or not raw_devs:
            raise SecurityBoundaryError("INVALID_COMPOSE_YAML", f"{svc_name}.devices 必须为非空列表", int(HTTPStatus.BAD_REQUEST))
        for dev_entry in raw_devs:
            if not isinstance(dev_entry, str) or not dev_entry.strip():
                raise SecurityBoundaryError("INVALID_COMPOSE_YAML", f"{svc_name}.devices 条目必须为非空字符串", int(HTTPStatus.BAD_REQUEST))
            _assert_no_control_chars(dev_entry, field_name=f"services.{svc_name}.devices")
            host_dev_part = _unescape_compose_dollars(dev_entry.strip().split(":", 1)[0])
            _assert_not_protected_host_path(host_dev_part, sandbox, allow_host_privilege=True)
            if ".." in host_dev_part.split("/"):
                raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "设备源路径不能包含 .. 段", int(HTTPStatus.BAD_REQUEST))
            findings.add("host_devices", f"{svc_name}: {dev_entry.strip()}", high_risk=True)

    if "volumes_from" in svc_cfg:
        if not allow_host_privilege:
            raise SecurityBoundaryError(
                "SYSTEM_MOUNT_DENIED",
                "安全基线禁止通过 volumes_from 继承其他容器挂载卷",
            )
        raw_vf = svc_cfg.get("volumes_from")
        if not isinstance(raw_vf, list) or not raw_vf:
            raise SecurityBoundaryError("INVALID_COMPOSE_YAML", f"{svc_name}.volumes_from 必须为非空列表", int(HTTPStatus.BAD_REQUEST))
        for vf_item in raw_vf:
            if not isinstance(vf_item, str) or not vf_item.strip():
                raise SecurityBoundaryError("INVALID_COMPOSE_YAML", f"{svc_name}.volumes_from 条目非法", int(HTTPStatus.BAD_REQUEST))
            _assert_no_control_chars(vf_item, field_name=f"services.{svc_name}.volumes_from")
            ref_ctr = vf_item.strip().removeprefix("container:").split(":", 1)[0]
            if vf_item.strip().startswith("container:"):
                container_refs.append(ref_ctr)
            if is_protected_container_name(ref_ctr):
                raise SecurityBoundaryError("PROTECTED_CONTAINER", "禁止通过 volumes_from 继承 miot_central 挂载卷")
            findings.add("external_resources", f"{svc_name}: volumes_from {vf_item.strip()}", high_risk=True)

    clean_sec_opts: list[str] | None = None
    if "security_opt" in svc_cfg:
        sec_opts = svc_cfg.get("security_opt")
        if not isinstance(sec_opts, list):
            raise SecurityBoundaryError("SECURITY_OPT_DOWNGRADE_DENIED", "security_opt 必须为字符串列表")
        clean_sec_opts = []
        for opt in sec_opts:
            if not isinstance(opt, str):
                raise SecurityBoundaryError("SECURITY_OPT_DOWNGRADE_DENIED", "security_opt 条目必须为字符串")
            _assert_no_control_chars(opt, field_name=f"services.{svc_name}.security_opt")
            opt_norm = opt.strip().lower().replace(" ", "")
            if opt_norm in ("no-new-privileges:true", "no-new-privileges=true"):
                clean_sec_opts.append("no-new-privileges:true")
            elif not allow_host_privilege:
                raise SecurityBoundaryError(
                    "SECURITY_OPT_DOWNGRADE_DENIED",
                    "安全基线禁止降级或自定义容器 seccomp / apparmor / no-new-privileges 隔离策略",
                )
            else:
                clean_sec_opts.append(opt.strip())
                findings.add(
                    "kernel_capabilities_and_security",
                    f"{svc_name}: security_opt={opt.strip()}",
                    high_risk=True,
                )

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
            if not CAP_IDENTIFIER_RE.fullmatch(norm_cap):
                raise SecurityBoundaryError(
                    "DANGEROUS_CAPABILITY_DENIED",
                    f"安全基线禁止授予非法或特权内核能力 {norm_cap or cap!r}",
                )
            if norm_cap not in ALLOWED_CAPS:
                if not allow_host_privilege:
                    raise SecurityBoundaryError(
                        "DANGEROUS_CAPABILITY_DENIED",
                        f"安全基线禁止授予高危、特权或非白名单内核能力 {norm_cap or cap!r}",
                    )
                findings.add(
                    "kernel_capabilities_and_security",
                    f"{svc_name}: cap_add={norm_cap}",
                    high_risk=(norm_cap in DANGEROUS_CAPS),
                )
            clean_caps.append(norm_cap)

    if allow_host_privilege:
        for k_sec in ("sysctls", "group_add", "device_cgroup_rules"):
            if k_sec in svc_cfg and svc_cfg[k_sec] is not None:
                val = svc_cfg[k_sec]
                if not isinstance(val, (list, dict)):
                    raise SecurityBoundaryError("INVALID_COMPOSE_YAML", f"{svc_name}.{k_sec} 类型非法", int(HTTPStatus.BAD_REQUEST))
                _assert_no_control_chars(val, field_name=f"services.{svc_name}.{k_sec}")
                summary_val = (
                    ", ".join(f"{k}={v}" for k, v in val.items())
                    if isinstance(val, dict)
                    else ", ".join(str(x) for x in val)
                )
                findings.add(
                    "kernel_capabilities_and_security",
                    f"{svc_name}: {k_sec} ({summary_val})",
                    high_risk=True,
                )

    return priv_enabled, clean_sec_opts, clean_caps


def audit_and_rewrite_compose_yaml(
    yaml_text: str,
    sandbox: DataPoolSandbox,
    *,
    stack_name: str | None = None,
    create_host_dirs: bool = True,
    out_pending_dirs: list[str] | None = None,
    allow_host_privilege: bool = False,
    out_host_privilege_findings: list[dict[str, Any]] | None = None,
    targets_include_protected_container: Callable[[list[str]], bool] | None = None,
    env_vars: dict[str, str] | None = None,
) -> str:
    """Parse Compose YAML/JSON into an AST, enforce host boundaries, and emit canonical JSON."""
    doc = parse_compose_document(yaml_text)
    if env_vars is not None:
        doc = _resolve_compose_env_interpolation(doc, env_vars)
    else:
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
    findings = _HostPrivilegeFindingsCollector()
    if "volumes" in doc and doc["volumes"] is not None:
        sanitized_doc["volumes"] = _audit_compose_top_volumes(
            doc["volumes"],
            effective_stack=effective_stack,
            sandbox=sandbox,
            pending_host_dirs=pending_host_dirs,
            declared_named_volumes=declared_named_volumes,
            allow_host_privilege=allow_host_privilege,
            findings=findings,
        )

    if "networks" in doc and doc["networks"] is not None:
        sanitized_doc["networks"] = _audit_compose_top_networks(
            doc["networks"],
            allow_host_privilege=allow_host_privilege,
            findings=findings,
        )

    clean_services: dict[str, Any] = {}
    container_refs: list[str] = []
    for svc_name, svc_cfg in services.items():
        if not CONTAINER_ID_OR_NAME_RE.fullmatch(str(svc_name)) or not isinstance(svc_cfg, dict):
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_YAML",
                f"服务定义非法: {svc_name}",
                int(HTTPStatus.BAD_REQUEST),
            )

        priv_enabled, clean_sec_opts, clean_caps = _audit_service_host_privilege_fields(
            svc_name,
            svc_cfg,
            sandbox=sandbox,
            allow_host_privilege=allow_host_privilege,
            findings=findings,
            container_refs=container_refs,
        )

        # Strict service-level key allowlist (always blocks env_file, build, runtime, cgroup_parent, etc.)
        allowed_svc_keys = ALLOWED_COMPOSE_SERVICE_KEYS | {"cap_add", "security_opt", "privileged"}
        if allow_host_privilege:
            allowed_svc_keys = (
                allowed_svc_keys
                | {"network_mode", "pid", "ipc", "uts", "userns_mode", "devices", "volumes_from", "sysctls", "group_add", "device_cgroup_rules"}
                | HOST_PRIVILEGE_EXTRA_SAFE_SERVICE_KEYS
            )
        unknown_svc_keys = set(svc_cfg.keys()) - allowed_svc_keys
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
        if allow_host_privilege:
            for extra_k in HOST_PRIVILEGE_EXTRA_SAFE_SERVICE_KEYS:
                if extra_k in clean_svc and clean_svc[extra_k] is not None:
                    _assert_no_control_chars(clean_svc[extra_k], field_name=f"services.{svc_name}.{extra_k}")
        if priv_enabled:
            clean_svc["privileged"] = True
        else:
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
                _audit_and_rewrite_service_volume(
                    v,
                    declared_named_volumes,
                    sandbox,
                    pending_host_dirs,
                    svc_name=svc_name,
                    allow_host_privilege=allow_host_privilege,
                    findings=findings,
                )
                for v in raw_vols
            ]

        clean_services[svc_name] = clean_svc

    if container_refs and targets_include_protected_container and targets_include_protected_container(container_refs):
        raise SecurityBoundaryError("PROTECTED_CONTAINER", "禁止引用受保护系统容器的命名空间或挂载卷")

    if out_pending_dirs is not None:
        out_pending_dirs.extend(pending_host_dirs)
    if out_host_privilege_findings is not None:
        out_host_privilege_findings.extend(findings.to_list())
    if create_host_dirs:
        for logical_dir in pending_host_dirs:
            sandbox.ensure_host_dir(logical_dir, validate_new_segments=False)

    sanitized_doc["services"] = clean_services
    output_doc = _escape_compose_dollars(sanitized_doc) if env_vars is not None else sanitized_doc
    return json.dumps(output_doc, ensure_ascii=False, indent=2) + "\n"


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
        if any(is_forbidden_ssrf_ip(cand) for cand in unwrap_ip_addresses(ip_obj)):
            raise SecurityBoundaryError(
                "SSRF_DOWNLOAD_DENIED",
                "禁止向回环、私网、链路本地或非公网地址发起 Compose 下载请求",
                int(HTTPStatus.BAD_REQUEST),
            )

    port = int(raw_port) if raw_port is not None else 443
    # Preserve existing percent escapes and URL separators; http.client needs ASCII.
    request_target = urllib.parse.quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if parsed.query:
        request_target += "?" + urllib.parse.quote(parsed.query, safe="/?%:@!$&'()*+,;=-._~")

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
    _verify_elf64_aarch64_header(header)


def _verify_elf64_aarch64_header(header: bytes) -> None:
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


@contextmanager
def _open_compose_response(
    url: str,
    timeout_sec: float,
    dns_resolver: Callable[..., Any],
    *,
    byte_range: str = "",
    cancelled: Callable[[], bool] | None = None,
) -> Iterator[tuple[http.client.HTTPResponse, str]]:
    current_url = url
    ssl_ctx = ssl.create_default_context()
    headers = {"User-Agent": "xiaomi-nas-plugin-hub-dockerctl/1.0", "Accept": "application/octet-stream, */*",
               "Accept-Encoding": "identity", "Connection": "close"}
    if byte_range:
        headers["Range"] = byte_range
    for hop in range(MAX_COMPOSE_REDIRECTS + 1):
        if cancelled and cancelled():
            raise TimeoutError
        clean_url, host, port, req_target, pinned_addrs = validate_compose_download_url(
            current_url,
            resolve_dns=True,
            dns_resolver=dns_resolver,
        )

        class _PinnedHTTPSConnection(http.client.HTTPSConnection):
            def connect(self) -> None:
                if cancelled and cancelled():
                    raise TimeoutError
                raw_sock = _connect_pinned_compose_socket(
                    pinned_addrs,
                    self.timeout,
                    self.source_address,
                )
                self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)

        conn = _PinnedHTTPSConnection(host, port, timeout=timeout_sec, context=ssl_ctx)
        try:
            conn.request("GET", req_target, headers=headers)
            with closing(conn.getresponse()) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    location = (resp.getheader("Location") or "").strip()
                    if not location or hop >= MAX_COMPOSE_REDIRECTS:
                        raise SecurityBoundaryError(
                            "COMPOSE_DOWNLOAD_FAILED", "Compose 下载重定向次数过多或缺少目标地址",
                            int(HTTPStatus.BAD_GATEWAY),
                        )
                    current_url = urllib.parse.urljoin(clean_url, location)
                    continue
                if resp.status != 200 and not (byte_range and resp.status == 206):
                    raise SecurityBoundaryError(
                        "COMPOSE_DOWNLOAD_FAILED", f"下载 Compose 二进制失败（上游 HTTP {resp.status}）",
                        int(HTTPStatus.BAD_GATEWAY),
                    )
                yield resp, clean_url
                return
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


def _probe_compose_download_source(
    url: str,
    deadline: float,
    stopped: threading.Event,
    mark_valid: Callable[[], None],
    dns_resolver: Callable[..., Any],
) -> None:
    def cancelled() -> bool:
        return stopped.is_set() or time.monotonic() >= deadline

    end = COMPOSE_PROBE_BYTES - 1
    with _open_compose_response(
        url, max(0.001, deadline - time.monotonic()), dns_resolver,
        byte_range=f"bytes=0-{end}", cancelled=cancelled,
    ) as (resp, _):
        if resp.status == 206:
            span = re.fullmatch(rf"bytes 0-{end}/([0-9]{{1,10}}|\*)", resp.getheader("Content-Range") or "", re.I)
            if not span or (span[1] != "*" and not COMPOSE_PROBE_BYTES <= int(span[1]) <= MAX_COMPOSE_DOWNLOAD_BYTES):
                raise SecurityBoundaryError("COMPOSE_DOWNLOAD_FAILED", "下载源返回了错误的文件范围", 502)
        header = bytearray()
        received = 0
        while received < COMPOSE_PROBE_BYTES:
            if cancelled():
                raise TimeoutError
            chunk = resp.read1(min(64 * 1024, COMPOSE_PROBE_BYTES - received))
            if not chunk:
                raise SecurityBoundaryError("COMPOSE_DOWNLOAD_FAILED", "下载源返回的 Compose 文件样本不完整", 502)
            received += len(chunk)
            if len(header) < 20:
                header.extend(chunk[:20 - len(header)])
                if len(header) == 20:
                    _verify_elf64_aarch64_header(header)
                    mark_valid()


def select_compose_download_sources(*, dns_resolver: Callable[..., Any] = socket.getaddrinfo) -> list[str]:
    """Race identical file prefixes; keep slow or untested candidates for full-download fallback."""
    deadline = time.monotonic() + COMPOSE_PROBE_TIMEOUT_SEC
    stopped = threading.Event()
    updates: queue.Queue[tuple[str, str, str]] = queue.Queue()

    def worker(url: str) -> None:
        try:
            _probe_compose_download_source(
                url, deadline, stopped, lambda: updates.put(("valid", url, "")), dns_resolver,
            )
            updates.put(("ready", url, ""))
        except TimeoutError:
            updates.put(("timeout", url, ""))
        except SecurityBoundaryError as exc:
            if isinstance(exc.__cause__, TimeoutError):
                updates.put(("timeout", url, ""))
            else:
                updates.put(("failed", url, exc.message))

    for url in COMPOSE_DOWNLOAD_SOURCES:
        threading.Thread(target=worker, args=(url,), daemon=True).start()
    valid: list[str] = []
    failures: dict[str, str] = {}
    pending = set(COMPOSE_DOWNLOAD_SOURCES)
    winner = None
    try:
        while pending:
            try:
                state, url, detail = updates.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                break
            if state == "valid":
                valid.append(url)
                continue
            pending.discard(url)
            if state == "ready":
                winner = url
                break
            if state == "failed":
                failures[url] = detail
    finally:
        stopped.set()

    order = ([winner] if winner else []) + valid + list(COMPOSE_DOWNLOAD_SOURCES)
    candidates = [url for url in dict.fromkeys(order) if url not in failures]
    if not candidates:
        reasons = "；".join(f"{COMPOSE_DOWNLOAD_SOURCES[url]}：{reason}" for url, reason in failures.items())
        raise SecurityBoundaryError("COMPOSE_DOWNLOAD_FAILED", f"所有 Compose 下载源探测失败：{reasons}", 502)
    return candidates


def download_compose_binary_to_file(
    url: str,
    dest_tmp: Path,
    max_bytes: int = MAX_COMPOSE_DOWNLOAD_BYTES,
    *,
    timeout_sec: float = 30.0,
    total_timeout_sec: float = 900.0,
    dns_resolver: Callable[..., Any] = socket.getaddrinfo,
    progress_cb: Callable[[int, int | None], None] | None = None,
) -> tuple[str, int, str]:
    deadline = time.monotonic() + total_timeout_sec
    with _open_compose_response(url, min(timeout_sec, total_timeout_sec), dns_resolver) as (resp, clean_url):
        raw_cl = (resp.getheader("Content-Length") or "").strip()
        expected_bytes: int | None = None
        if raw_cl:
            try:
                parsed_cl = int(raw_cl)
                if parsed_cl > max_bytes:
                    raise SecurityBoundaryError(
                        "COMPOSE_DOWNLOAD_TOO_LARGE",
                        f"Compose 二进制体积超过上限（最大允许 {max_bytes // (1024 * 1024)} MiB）",
                        int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
                    )
                if parsed_cl >= 0:
                    expected_bytes = parsed_cl
            except ValueError:
                pass
        hasher = hashlib.sha256()
        total_bytes = 0
        last_cb_mono = 0.0
        open_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            open_flags |= os.O_NOFOLLOW
        if hasattr(os, "O_BINARY"):
            open_flags |= os.O_BINARY
        fd = os.open(dest_tmp, open_flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as out_fp:
                while True:
                    if time.monotonic() >= deadline:
                        raise SecurityBoundaryError("COMPOSE_DOWNLOAD_TIMEOUT", "Compose 二进制下载总时限已到，请重试", int(HTTPStatus.GATEWAY_TIMEOUT))
                    # read1 permits a deadline check after each received block,
                    # rather than waiting for an entire requested buffer.
                    chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                    if time.monotonic() >= deadline:
                        raise SecurityBoundaryError("COMPOSE_DOWNLOAD_TIMEOUT", "Compose 二进制下载总时限已到，请重试", int(HTTPStatus.GATEWAY_TIMEOUT))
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
                    if progress_cb is not None:
                        now_mono = time.monotonic()
                        if now_mono - last_cb_mono >= 0.2:
                            last_cb_mono = now_mono
                            try:
                                progress_cb(total_bytes, expected_bytes)
                            except Exception:
                                pass
                if expected_bytes is not None and total_bytes != expected_bytes:
                    raise SecurityBoundaryError(
                        "COMPOSE_DOWNLOAD_FAILED", "Compose 文件下载不完整，请重试",
                        int(HTTPStatus.BAD_GATEWAY),
                    )
                if progress_cb is not None and total_bytes > 0:
                    try:
                        progress_cb(total_bytes, expected_bytes)
                    except Exception:
                        pass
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
        monotonic_clock: Callable[[], float] = time.monotonic,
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
        host_privilege_euid_getter: Callable[[], int] | None = None,
        engine_client: DockerEngineClient | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        upgrade_poll_interval_sec: float = UPGRADE_POLL_INTERVAL_SEC,
        no_healthcheck_stability_sec: float = NO_HEALTHCHECK_STABILITY_SEC,
        notification_reporter: HubNotificationReporter | None = None,
        overview_cache_ttl_sec: float = OVERVIEW_CACHE_TTL_SEC,
        compose_probe_cache_ttl_sec: float = COMPOSE_PROBE_CACHE_TTL_SEC,
    ) -> None:
        self.state_dir = ensure_private_dir(state_dir, mode=0o700)
        self.compose_dir = ensure_private_dir(compose_dir, mode=0o700)
        self.compose_bin_dir = compose_bin_dir if compose_bin_dir is not None else (self.state_dir / "bin")
        self.image_meta_file = self.state_dir / "image-metadata.json"
        self.compose_meta_file = self.state_dir / "compose-engine-meta.json"
        self.host_privilege = HostPrivilegeStore(
            self.state_dir,
            wall_clock=wall_clock,
            monotonic_clock=monotonic_clock,
            euid_getter=host_privilege_euid_getter,
        )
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
        self.monotonic_clock = monotonic_clock
        self._engine_client = engine_client
        self._sleep_fn = sleep_fn
        self._upgrade_poll_interval_sec = max(0.001, float(upgrade_poll_interval_sec))
        self._no_healthcheck_stability_sec = max(0.0, float(no_healthcheck_stability_sec))
        self.container_upgrades_dir = self.state_dir / "container-upgrades"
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
        # Status probes may use the installed binary while a download or deployment runs.
        self._managed_probe_lock = threading.Lock()
        self._compose_probe_cache_ttl_sec = max(0.0, float(compose_probe_cache_ttl_sec))
        self._compose_probe_cache: tuple[
            tuple[Any, ...],
            float,
            tuple[dict[str, Any], list[str] | None, str],
        ] | None = None
        self._overview_cache_ttl_sec = max(0.0, float(overview_cache_ttl_sec))
        self._overview_cache_lock = threading.Lock()
        self._overview_generation = 0
        self._overview_cache: dict[tuple[str, bool], tuple[int, float, dict[str, Any]]] = {}
        self._overview_inflight: dict[tuple[str, bool], tuple[int, threading.Event, list[Any]]] = {}
        self._overview_executor: ThreadPoolExecutor | None = None
        self._stack_locks: dict[str, threading.RLock] = {}
        self._stack_meta_locks: dict[str, threading.RLock] = {}
        self._ops_lock = threading.Lock()
        self._recovering_upgrade_ids: set[str] = set()
        self.operations_state_file = self.state_dir / "operations-state.json"
        self._operations: dict[str, dict[str, Any]] = {}
        self._op_order: list[str] = []
        self._op_events: dict[str, threading.Event] = {}
        self._op_threads: set[threading.Thread] = set()
        self._owns_notifier = notification_reporter is None
        self._notifier = notification_reporter or HubNotificationReporter("dockerctl", "Docker 控制台")
        interrupted_ids: list[str] = []
        reconciled_ops = reconcile_interrupted_operations(
            self.operations_state_file,
            wall_clock=self.wall_clock,
            max_records=MAX_RETAINED_OPERATIONS,
            interrupted_ids=interrupted_ids,
        )
        interrupted_id_set = set(interrupted_ids)
        for item in reconciled_ops:
            oid = item["operationId"]
            self._operations[oid] = {
                **item,
                "status": item["operationStatus"],
                "errorMessage": item.get("error"),
            }
            self._op_order.append(oid)
            if oid in interrupted_id_set:
                self._report_operation_notification(item)
        self._pulled_at_map: dict[str, int] = self._load_image_meta()

    def get_host_privilege_status(self) -> dict[str, Any]:
        return self.host_privilege.get_status()

    def update_readiness(self) -> tuple[bool, str]:
        with self._ops_lock:
            active = any(
                op.get("status") in ACTIVE_OP_STATUSES
                for op in self._operations.values()
            )
        if active:
            return True, "正在执行容器或镜像操作"
        return False, ""

    def is_host_privilege_enabled(self) -> bool:
        return self.host_privilege.is_enabled()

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
        with self._overview_cache_lock:
            executor = self._overview_executor
            self._overview_executor = None
        if executor is not None:
            executor.shutdown(wait=True)
        if self._owns_notifier:
            self._notifier.close(timeout=1.5)

    def _get_overview_executor(self) -> ThreadPoolExecutor:
        with self._overview_cache_lock:
            if self._overview_executor is None:
                self._overview_executor = ThreadPoolExecutor(
                    max_workers=OVERVIEW_PROBE_WORKERS,
                    thread_name_prefix="dockerctl-overview",
                )
            return self._overview_executor

    def _invalidate_compose_probe_cache(self) -> None:
        with self._managed_probe_lock:
            self._compose_probe_cache = None

    def invalidate_overview_cache(self, *, include_compose_probe: bool = False) -> None:
        with self._overview_cache_lock:
            self._overview_generation += 1
            self._overview_cache.clear()
            self._overview_inflight.clear()
        if include_compose_probe:
            self._invalidate_compose_probe_cache()

    _DOCKER_NOTIF_TEST_IDS: dict[str, str] = {
        "pull_image": "docker-pull-operation-card",
        "container_upgrade": "docker-container-upgrade-operation-card",
        "compose_engine_install": "docker-compose-engine-operation-card",
        "compose_up": "docker-compose-up-operation-card",
        "compose_pull": "docker-compose-pull-operation-card",
        "compose_down": "docker-compose-down-operation-card",
    }

    def _report_operation_notification(self, op_view: dict[str, Any] | None) -> None:
        if not op_view:
            return
        self._notifier.report_operation(
            op_view,
            id_prefix="dockerctl:op",
            test_id_map=self._DOCKER_NOTIF_TEST_IDS,
        )

    def _remove_operation_notification(self, op_id: str) -> None:
        safe_op_id = re.sub(r"[^A-Za-z0-9:._-]", "_", str(op_id or ""))
        self._notifier.remove(f"dockerctl:op:{safe_op_id}"[:96])

    def _get_engine_client(self) -> DockerEngineClient:
        if self._engine_client is None:
            self._engine_client = DockerEngineClient()
        return self._engine_client

    @staticmethod
    def _compact_operation_result(result: dict[str, Any]) -> dict[str, Any]:
        compact = copy.deepcopy(result)
        compact.pop("images", None)
        compact.pop("composeStacks", None)
        compact.pop("containers", None)
        return compact

    @staticmethod
    def _default_operation_meta(kind: str, target: str) -> tuple[str, str, str]:
        if kind == "pull_image":
            return f"docker:pull:{target}", f"拉取镜像 {target}", "连接镜像仓库"
        if kind == "container_upgrade":
            return f"docker:upgrade:{target}", f"升级容器 {target}", "校验容器与镜像"
        if kind == "compose_engine_install":
            return "docker:compose-engine", "安装受管 Compose 引擎", "校验下载地址与目录"
        if kind == "compose_up":
            return f"docker:compose:{target}", f"部署 Compose 栈 {target}", "校验 Compose 配置"
        if kind == "compose_pull":
            return f"docker:compose:{target}", f"拉取并更新 Compose 栈 {target}", "校验 Compose 配置"
        if kind == "compose_down":
            return f"docker:compose:{target}", f"清理 Compose 栈 {target}", "准备停止并清理容器与网络"
        return f"docker:{kind}:{target}", target or kind, "准备执行"

    @staticmethod
    def _public_operation_view(
        op: dict[str, Any],
        *,
        include_result: bool = False,
    ) -> dict[str, Any]:
        return build_operation_public_view(op, include_result=include_result)

    def _persist_operations_locked(self) -> None:
        try:
            save_operation_state_snapshot(
                self.operations_state_file,
                [self._operations[oid] for oid in self._op_order if oid in self._operations],
                max_records=MAX_RETAINED_OPERATIONS,
            )
        except OSError:
            pass

    def _prune_operations_locked(self) -> None:
        finished_ids = [
            oid
            for oid in self._op_order
            if oid in self._operations and self._operations[oid]["status"] not in ACTIVE_OP_STATUSES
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
        resource_key, title, initial_stage = self._default_operation_meta(kind, target)
        record = {
            "operationId": op_id,
            "kind": kind,
            "target": target,
            "resourceKey": resource_key,
            "title": title,
            "status": "running",
            "stage": initial_stage,
            "progressMode": "indeterminate",
            "percent": None,
            "detail": initial_stage,
            "startedAtMs": now_ms,
            "updatedAtMs": now_ms,
            "finishedAtMs": None,
            "result": None,
            "errorCode": None,
            "errorMessage": None,
            "errorStatus": None,
            "errorDetails": None,
        }
        with self._ops_lock:
            self._operations[op_id] = record
            self._op_order.append(op_id)
            self._op_events[op_id] = done_ev
            self._prune_operations_locked()
            self._persist_operations_locked()
            view = self._public_operation_view(record, include_result=False)
            self._report_operation_notification(view)
        self.invalidate_overview_cache()
        return op_id, done_ev

    def _update_operation_progress(
        self,
        op_id: str | None,
        *,
        stage: str | None = None,
        progress_mode: str | None = None,
        percent: float | None = None,
        detail: str | None = None,
    ) -> None:
        if not op_id:
            return
        now_ms = int(self.wall_clock() * 1000)
        view: dict[str, Any] | None = None
        with self._ops_lock:
            op = self._operations.get(op_id)
            if op is None or op["status"] not in ACTIVE_OP_STATUSES:
                return
            if stage is not None:
                op["stage"] = stage
            if progress_mode is not None:
                op["progressMode"] = progress_mode
            if progress_mode == "indeterminate":
                op["percent"] = None
            elif percent is not None:
                op["percent"] = round(max(0.0, min(100.0, float(percent))), 1)
            if detail is not None:
                op["detail"] = detail
            op["updatedAtMs"] = now_ms
            view = self._public_operation_view(op, include_result=False)
            self._report_operation_notification(view)

    def _find_active_operation(
        self,
        *,
        kinds: tuple[str, ...],
        exclude_op_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self._ops_lock:
            for oid in reversed(self._op_order):
                if exclude_op_id and oid == exclude_op_id:
                    continue
                op = self._operations.get(oid)
                if op is None:
                    continue
                if op["status"] in ACTIVE_OP_STATUSES and op["kind"] in kinds:
                    return self._public_operation_view(op, include_result=False)
        return None

    def _finish_operation_success(self, op_id: str, result: dict[str, Any]) -> None:
        now_ms = int(self.wall_clock() * 1000)
        compact_result = self._compact_operation_result(result)
        view: dict[str, Any] | None = None
        with self._ops_lock:
            op = self._operations.get(op_id)
            ev = self._op_events.get(op_id)
            if op is not None:
                op["status"] = "succeeded"
                op["stage"] = "已完成"
                if op.get("progressMode") == "determinate":
                    op["percent"] = 100.0
                op["updatedAtMs"] = now_ms
                op["finishedAtMs"] = now_ms
                op["result"] = compact_result
                self._persist_operations_locked()
                view = self._public_operation_view(op, include_result=False)
                self._report_operation_notification(view)
            if ev is not None:
                ev.set()
        self.invalidate_overview_cache()

    def _finish_operation_error(self, op_id: str, exc: Exception) -> None:
        now_ms = int(self.wall_clock() * 1000)
        needs_confirm = isinstance(
            exc,
            (HostPrivilegeConfirmationRequired, ContainerUpgradeConfirmationRequired),
        )
        view: dict[str, Any] | None = None
        with self._ops_lock:
            op = self._operations.get(op_id)
            ev = self._op_events.get(op_id)
            if op is not None:
                op["status"] = "failed"
                op["stage"] = "执行失败"
                op["progressMode"] = "indeterminate"
                op["percent"] = None
                op["updatedAtMs"] = now_ms
                op["finishedAtMs"] = now_ms
                if needs_confirm:
                    op["errorCode"] = exc.code
                    op["errorMessage"] = exc.message
                    op["errorStatus"] = int(exc.status)
                    op["errorDetails"] = exc.to_details()
                elif isinstance(exc, SecurityBoundaryError):
                    op["errorCode"] = exc.code
                    op["errorMessage"] = exc.message
                    op["errorStatus"] = int(exc.status)
                    op["errorDetails"] = None
                else:
                    op["errorCode"] = "INTERNAL_ERROR"
                    op["errorMessage"] = "后台执行失败，请检查 Docker 服务状态后重试"
                    op["errorStatus"] = int(HTTPStatus.INTERNAL_SERVER_ERROR)
                    op["errorDetails"] = None
                self._persist_operations_locked()
                if needs_confirm:
                    self._remove_operation_notification(op_id)
                else:
                    view = self._public_operation_view(op, include_result=False)
                    self._report_operation_notification(view)
            if ev is not None:
                ev.set()
        self.invalidate_overview_cache()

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

    def list_operations(self, *, overview_only: bool = False) -> list[dict[str, Any]]:
        with self._ops_lock:
            operations = (self._operations[oid] for oid in reversed(self._op_order) if oid in self._operations)
            if overview_only:
                now_ms = int(self.wall_clock() * 1000)
                cutoff_ms = now_ms - OVERVIEW_FINISHED_WINDOW_MS
                operations = (
                    op for op in operations
                    if op["status"] in ACTIVE_OP_STATUSES or op["status"] == "interrupted"
                    or cutoff_ms <= (op.get("finishedAtMs") or op["updatedAtMs"]) <= now_ms
                )
            return [self._public_operation_view(op) for op in operations]

    def _run_tracked_operation(
        self,
        *,
        kind: str,
        target: str,
        wait_timeout_sec: float | None,
        runner_fn: Callable[[str], dict[str, Any]],
        release_slot: Callable[[], None],
    ) -> tuple[int, dict[str, Any]]:
        op_id = None
        th = None
        try:
            op_id, done_ev = self._create_operation(kind=kind, target=target)
            sync_result_box: list[dict[str, Any] | None] = [None]
            sync_exc_box: list[Exception | None] = [None]

            def _worker() -> None:
                try:
                    # A caller can retry as soon as it observes the terminal status.
                    try:
                        res = runner_fn(op_id)
                    finally:
                        release_slot()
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
            th.start()
        except Exception as exc:
            release_slot()
            if th is not None:
                with self._ops_lock:
                    self._op_threads.discard(th)
            if op_id is not None:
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

        with self._ops_lock:
            op = self._operations.get(op_id)
            accepted_view = (
                self._public_operation_view(op, include_result=False)
                if op is not None
                else {"operationId": op_id, "operationStatus": "running", "kind": kind, "target": target}
            )
        return int(HTTPStatus.ACCEPTED), {"ok": True, "accepted": True, **accepted_view}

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

    def _container_rows(self) -> list[dict[str, Any]]:
        rc, out, err = self.cmd_runner([self.docker_bin, "ps", "-a", "--no-trunc", "--format", "{{json .}}"], 15.0)
        if rc != 0:
            raise classify_docker_cli_error(err, "DAEMON_UNAVAILABLE")
        try:
            return [json.loads(line) for line in out.splitlines() if line.strip()]
        except ValueError as exc:
            raise SecurityBoundaryError("DAEMON_UNAVAILABLE", "Docker 守护进程返回了无效的容器列表数据", 502) from exc

    def _fetch_container_stats(self) -> dict[str, tuple[float, str]]:
        stats_by_name: dict[str, tuple[float, str]] = {}
        try:
            rc_st, out_st, _ = self.cmd_runner(
                [self.docker_bin, "stats", "--no-stream", "--format", "{{json .}}"],
                10.0,
            )
        except SecurityBoundaryError as exc:
            if exc.code not in ("PULL_TIMEOUT", "COMMAND_TIMEOUT"):
                raise
            return stats_by_name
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
        return stats_by_name

    def _probe_containers_snapshot(
        self,
        container_ids: list[str],
        *,
        timeout_sec: float = 15.0,
    ) -> _ContainerInspectResult:
        if not container_ids:
            return _ContainerInspectResult(items={})
        try:
            rc_ins, raw, err_ins = self.cmd_runner(
                [
                    self.docker_bin,
                    "container",
                    "inspect",
                    "--format",
                    _CONTAINER_INSPECT_FORMAT,
                    "--",
                    *container_ids,
                ],
                timeout_sec,
            )
        except SecurityBoundaryError as exc:
            if exc.code not in ("PULL_TIMEOUT", "COMMAND_TIMEOUT"):
                raise
            return _ContainerInspectResult(items=None, strict_error=exc)
        if rc_ins != 0:
            return _ContainerInspectResult(items=None, strict_error=classify_docker_cli_error(err_ins))
        inspected: dict[str, dict[str, Any]] = {}
        parse_error: SecurityBoundaryError | None = None
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line)
                if not isinstance(item, dict):
                    raise ValueError("container inspect item must be a JSON object")
                cid = str(item.get("id") or "").strip()
                if not cid:
                    raise KeyError("id")
                inspected[cid] = item
            except (KeyError, TypeError, ValueError):
                if parse_error is None:
                    parse_error = SecurityBoundaryError(
                        "INVALID_DOCKER_INVENTORY", "Docker 返回的容器占用清单不完整", 502
                    )
                continue
        return _ContainerInspectResult(items=inspected, strict_error=parse_error)

    def _inspect_containers_snapshot(
        self,
        container_ids: list[str],
        *,
        strict: bool = False,
    ) -> dict[str, dict[str, Any]] | None:
        probe = self._probe_containers_snapshot(container_ids, timeout_sec=15.0 if strict else 10.0)
        if strict:
            if probe.strict_error is not None:
                raise probe.strict_error
            return probe.items or {}
        return probe.items

    def list_containers(
        self,
        rows: list[dict[str, Any]] | None = None,
        *,
        stats_by_name: Mapping[str, tuple[float, str]] | None = None,
        container_inspect: Mapping[str, dict[str, Any]] | _ContainerInspectResult | None = None,
    ) -> list[dict[str, Any]]:
        if rows is None:
            rows = self._container_rows()
        resolved_stats = self._fetch_container_stats() if stats_by_name is None else stats_by_name

        raw_containers: list[dict[str, Any]] = []
        ids_to_inspect: list[str] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("ID") or "").strip()
            cnames = _parse_docker_names(item.get("Names"))
            cname = cnames[0] if cnames else ""
            raw_state = str(item.get("State") or "").strip().lower()
            norm_state = raw_state if raw_state in {"running", "restarting", "paused"} else "exited"
            cpu_pct, mem_txt = next(
                (resolved_stats[n] for n in cnames if n in resolved_stats),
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
            if isinstance(container_inspect, _ContainerInspectResult):
                inspected = container_inspect.items
            elif container_inspect is None:
                inspected = self._inspect_containers_snapshot(ids_to_inspect, strict=False)
            else:
                inspected = container_inspect
            if inspected:
                for entry in raw_containers:
                    full_id = entry.get("fullId", "")
                    info = inspected.get(full_id)
                    if not isinstance(info, dict):
                        continue
                    pol_clean = str(info.get("restartPolicy") or "").strip()
                    labels = info.get("labels") if isinstance(info.get("labels"), dict) else {}
                    raw_compose = str(labels.get("com.docker.compose.project") or "").strip()
                    compose_proj = "" if raw_compose in ("", "<no value>") else raw_compose
                    raw_m1 = str(labels.get("com.xiaomi-nas-plugin-hub.managed") or "").strip().lower()
                    raw_m2 = str(labels.get("io.xiaomi.pluginhub.managed") or "").strip().lower()
                    managed = raw_m1 == "true" or raw_m2 == "true"
                    image_id = str(info.get("image") or "").strip()
                    entry["imageId"] = image_id
                    if pol_clean in VALID_RESTART_POLICIES:
                        entry["restartPolicy"] = pol_clean
                    raw_nano_cpus = info.get("nanoCpus")
                    if isinstance(raw_nano_cpus, (int, float)) and not isinstance(raw_nano_cpus, bool) and raw_nano_cpus > 0:
                        entry["cpuLimitCores"] = round(float(raw_nano_cpus) / 1_000_000_000.0, 4)
                    else:
                        entry["cpuLimitCores"] = 0
                    raw_mem_bytes = info.get("memory")
                    if isinstance(raw_mem_bytes, (int, float)) and not isinstance(raw_mem_bytes, bool) and raw_mem_bytes > 0:
                        entry["memoryLimitBytes"] = int(raw_mem_bytes)
                    else:
                        entry["memoryLimitBytes"] = 0
                    entry["composeProject"] = compose_proj
                    entry["managedByHub"] = managed
        for entry in raw_containers:
            entry.pop("fullId", None)
            entry.setdefault("cpuLimitCores", 0)
            entry.setdefault("memoryLimitBytes", 0)
            entry.setdefault("composeProject", "")
            entry.setdefault("managedByHub", False)
            cname = str(entry.get("name") or "")
            if entry["protectedSystem"]:
                entry["upgradeSupported"] = False
                entry["upgradeDisabledReason"] = "小米 NAS 系统核心容器 miot_central 禁止单容器重建升级"
            elif entry["managedByHub"]:
                entry["upgradeSupported"] = False
                entry["upgradeDisabledReason"] = "插件托管容器请在对应插件工作台管理或升级"
            elif entry["composeProject"]:
                entry["upgradeSupported"] = False
                entry["upgradeDisabledReason"] = (
                    f"属于 Compose 编排栈「{entry['composeProject']}」，请在「Compose 编排」页更新"
                )
            elif BACKUP_NAME_MARKER in cname:
                entry["upgradeSupported"] = False
                entry["upgradeDisabledReason"] = "此容器为升级备份残留容器，请通过顶部恢复横幅处理"
            else:
                entry["upgradeSupported"] = True
                entry["upgradeDisabledReason"] = ""
        return raw_containers

    def _fetch_raw_images_output(self) -> str:
        rc, out, err = self.cmd_runner([self.docker_bin, "images", "--no-trunc", "--format", "{{json .}}"], 15.0)
        if rc != 0:
            raise classify_docker_cli_error(err, "DAEMON_UNAVAILABLE")
        return out

    def list_images(
        self,
        sort_order: str = "pulled_desc",
        containers_snapshot: list[dict[str, Any]] | None = None,
        *,
        prune_missing_meta: bool = False,
        raw_images_output: str | None = None,
    ) -> list[dict[str, Any]]:
        if sort_order not in VALID_IMAGE_SORTS:
            raise SecurityBoundaryError("INVALID_SORT_ORDER", "不支持的镜像排序方式", int(HTTPStatus.BAD_REQUEST))
        containers = self.list_containers() if containers_snapshot is None else containers_snapshot
        used_images = {c.get("imageId") or c["image"] for c in containers}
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
        out = self._fetch_raw_images_output() if raw_images_output is None else raw_images_output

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

    @staticmethod
    def _summarize_stack_containers(
        stack_name: str,
        containers_snapshot: list[dict[str, Any]],
    ) -> tuple[str, int, int, list[dict[str, Any]]]:
        target_key = stack_name.strip().lower()
        linked: list[dict[str, Any]] = []
        running_count = 0
        for item in containers_snapshot:
            if not isinstance(item, dict):
                continue
            proj = str(item.get("composeProject") or "").strip().lower()
            if proj != target_key:
                continue
            state = str(item.get("state") or "exited").strip().lower()
            if state == "running":
                running_count += 1
            linked.append(
                {
                    "id": str(item.get("id") or ""),
                    "name": str(item.get("name") or ""),
                    "image": str(item.get("image") or ""),
                    "state": state,
                    "statusText": str(item.get("statusText") or item.get("status") or ""),
                    "ports": str(item.get("ports") or "-"),
                }
            )
        total_count = len(linked)
        if total_count == 0:
            status = "empty"
        elif running_count == total_count:
            status = "running"
        elif running_count > 0:
            status = "partial"
        else:
            status = "stopped"
        return status, running_count, total_count, linked

    @staticmethod
    def _count_compose_services(compose_file: Path) -> int:
        try:
            raw = compose_file.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("services"), dict):
                return len(parsed["services"])
        except (OSError, ValueError):
            pass
        return 0

    def _safe_containers_snapshot(
        self,
        containers_snapshot: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if containers_snapshot is not None:
            return containers_snapshot
        try:
            return self.list_containers()
        except Exception:
            return []

    def list_compose_stacks(
        self,
        containers_snapshot: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        stacks: list[dict[str, Any]] = []
        if not self.compose_dir.is_dir():
            return stacks
        live_containers = self._safe_containers_snapshot(containers_snapshot)
        for child in sorted(self.compose_dir.iterdir(), key=lambda p: p.name):
            with self._get_stack_meta_lock(child.name):
                try:
                    if not child.is_dir() or child.is_symlink():
                        continue
                    yml = child / "compose.yaml"
                    candidate_yml = child / "compose.candidate.yaml"
                    uncommitted = child / ".uncommitted"
                    env_file = child / ".env"
                    if (
                        yml.is_file()
                        and not yml.is_symlink()
                        and not uncommitted.exists()
                        and not uncommitted.is_symlink()
                    ):
                        status, running_count, total_count, linked = self._summarize_stack_containers(
                            child.name, live_containers
                        )
                        env_count = 0
                        if env_file.is_file() and not env_file.is_symlink():
                            try:
                                env_count = len(read_compose_env_file(env_file))
                            except SecurityBoundaryError:
                                env_count = 0
                        entry: dict[str, Any] = {
                            "name": child.name,
                            "updatedAt": int(yml.stat().st_mtime),
                            "status": status,
                            "serviceCount": self._count_compose_services(yml),
                            "runningCount": running_count,
                            "totalCount": total_count,
                            "hasEnv": env_count > 0,
                            "envCount": env_count,
                            "containers": linked,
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
        try:
            raw = read_private_json(self.compose_meta_file)
        except (OSError, SecurityBoundaryError):
            return None
        return raw if isinstance(raw, dict) else None

    def _default_find_trusted_native_compose_plugin(self) -> str | None:
        if not self._trusted_host_compose_verifier(
            self.docker_bin,
            TRUSTED_EXTERNAL_COMPOSE_DIRS,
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

    def _verify_managed_compose_binary(
        self,
        meta: dict[str, Any] | None = None,
    ) -> tuple[bool, str, str, str, bool]:
        """Verify on-disk managed binary integrity and classify trust tier without executing it."""
        try:
            if self.compose_bin_dir.is_symlink():
                return False, "", "受管 Compose 目录为符号链接，已禁止探测与执行。", "untrusted", False
            managed_bin = self._managed_compose_bin_path()
            if managed_bin.is_symlink():
                return False, "", "受管 Compose 二进制为符号链接，已禁止探测与执行。", "untrusted", False
            dir_st = self.compose_bin_dir.lstat()
            bin_st = managed_bin.lstat()
            if not stat.S_ISDIR(dir_st.st_mode) or not stat.S_ISREG(bin_st.st_mode):
                return False, "", "受管 Compose 目标不是常规可执行文件。", "untrusted", False
            if not os.access(managed_bin, os.X_OK):
                return False, "", "受管 Compose 二进制缺少可执行权限。", "untrusted", False
            if os.name == "posix":
                allowed_uids = {0, os.geteuid()}
                if dir_st.st_uid not in allowed_uids or (dir_st.st_mode & 0o022) != 0:
                    return False, "", "受管 Compose 目录属主或写权限不符合安全基线，已禁止执行。", "untrusted", False
                if (
                    bin_st.st_uid not in allowed_uids
                    or (bin_st.st_mode & 0o022) != 0
                    or (bin_st.st_mode & 0o6000) != 0
                    or (bin_st.st_mode & 0o111) == 0
                ):
                    return False, "", "受管 Compose 二进制属主或权限位异常，已禁止执行。", "untrusted", False
            actual_sha = _sha256_regular_file(managed_bin, MAX_COMPOSE_DOWNLOAD_BYTES)
        except (OSError, SecurityBoundaryError) as exc:
            detail = exc.message if isinstance(exc, SecurityBoundaryError) else str(exc)
            return False, "", f"受管 Compose 二进制完整性校验失败：{detail}", "untrusted", False

        if actual_sha in self._trusted_compose_sha256s:
            return True, actual_sha, "", "official_trusted", False

        loaded_meta = meta if meta is not None else self._load_compose_engine_meta()
        meta_source = str((loaded_meta or {}).get("digestTrustSource") or "").strip()
        meta_sha = str((loaded_meta or {}).get("sha256") or "").strip().lower()
        if (
            meta_source in ("host_privileged_user_sha256", "host_privileged_recorded_sha256")
            and SHA256_HEX_RE.fullmatch(meta_sha)
            and hmac.compare_digest(actual_sha, meta_sha)
        ):
            if self.is_host_privilege_enabled():
                return True, actual_sha, "", meta_source, True
            return (
                False,
                actual_sha,
                "当前受管 Compose 二进制为宿主级非官方版本；宿主级权限模式已关闭或被撤销，已禁止探测与执行（请重新开启宿主级模式、安装官方版本或卸载受管引擎）。",
                meta_source,
                True,
            )

        return (
            False,
            actual_sha,
            "受管 Compose 二进制 SHA-256 未匹配当前普通模式官方可信摘要或已登记元数据，已拒绝探测与执行；请重新安装官方版本或卸载受管引擎。",
            "untrusted",
            False,
        )

    @staticmethod
    def _lstat_cache_fingerprint(path: Path) -> tuple[Any, ...] | None:
        try:
            st = path.lstat()
        except OSError:
            return None
        return (
            st.st_dev,
            st.st_ino,
            st.st_size,
            st.st_mtime_ns,
            st.st_ctime_ns,
            st.st_mode,
            st.st_uid,
            st.st_gid,
        )

    def _compose_probe_cache_key(self) -> tuple[Any, ...]:
        managed_bin = self._managed_compose_bin_path()
        try:
            managed_exec = os.access(managed_bin, os.X_OK)
        except OSError:
            managed_exec = False
        native_bin = (self._native_compose_plugin_finder() or "").strip()
        ext_bin = (self._external_compose_which() or "").strip()
        return (
            self._lstat_cache_fingerprint(self.compose_bin_dir),
            self._lstat_cache_fingerprint(managed_bin),
            managed_exec,
            self._lstat_cache_fingerprint(self.compose_meta_file),
            bool(self.is_host_privilege_enabled()),
            native_bin,
            self._lstat_cache_fingerprint(Path(native_bin)) if native_bin else None,
            ext_bin,
            self._lstat_cache_fingerprint(Path(ext_bin)) if ext_bin else None,
        )

    def _probe_compose_engine(self, *, force: bool = False) -> tuple[dict[str, Any], list[str] | None, str]:
        with self._managed_probe_lock:
            cache_key = self._compose_probe_cache_key()
            now = self.monotonic_clock()
            cached = self._compose_probe_cache
            if (
                not force
                and cached is not None
                and self._compose_probe_cache_ttl_sec > 0.0
                and cached[0] == cache_key
                and 0.0 <= (now - cached[1]) < self._compose_probe_cache_ttl_sec
            ):
                payload, cmd_prefix, err_text = cached[2]
                return (
                    copy.deepcopy(payload),
                    list(cmd_prefix) if cmd_prefix is not None else None,
                    err_text,
                )
            result = self._probe_installed_engines()
            post_key = self._compose_probe_cache_key()
            if self._compose_probe_cache_ttl_sec > 0.0 and post_key == cache_key:
                post_now = self.monotonic_clock()
                self._compose_probe_cache = (
                    post_key,
                    post_now,
                    (
                        copy.deepcopy(result[0]),
                        list(result[1]) if result[1] is not None else None,
                        result[2],
                    ),
                )
            else:
                self._compose_probe_cache = None
            return result

    def _probe_installed_engines(self) -> tuple[dict[str, Any], list[str] | None, str]:
        def probe_version(binary: str) -> tuple[int, str, str]:
            try:
                return self.cmd_runner([binary, "version"], 10.0)
            except (SecurityBoundaryError, OSError):
                return -1, "", "Compose 候选无法运行"

        native_bin = (self._native_compose_plugin_finder() or "").strip()
        native_rc, native_out, native_err = -1, "", ""
        if native_bin:
            native_rc, native_out, native_err = probe_version(native_bin)
        managed_bin = self._managed_compose_bin_path()
        managed_installed = self._is_managed_compose_regular_file()
        meta = self._load_compose_engine_meta() if managed_installed else None
        managed_trusted = False
        managed_actual_sha = ""
        managed_untrusted_reason = ""
        digest_trust_source = "untrusted"
        requires_host_priv = False
        if managed_installed:
            (
                managed_trusted,
                managed_actual_sha,
                managed_untrusted_reason,
                digest_trust_source,
                requires_host_priv,
            ) = self._verify_managed_compose_binary(meta=meta)
        base_payload: dict[str, Any] = {
            "available": False,
            "source": "missing",
            "version": "",
            "managedInstalled": managed_installed,
            "managedTrusted": managed_trusted if managed_installed else False,
            "managedUntrustedReason": managed_untrusted_reason if (managed_installed and not managed_trusted) else "",
            "managedDigestTrustSource": digest_trust_source if managed_installed else None,
            "managedRequiresHostPrivilege": requires_host_priv if managed_installed else False,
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

        if native_bin and native_rc == 0:
            payload = dict(base_payload)
            payload["available"] = True
            payload["source"] = "native_plugin"
            payload["version"] = _parse_compose_version_output(native_out)
            payload["binaryPath"] = native_bin
            return payload, [native_bin], ""

        if managed_installed and managed_trusted:
            m_rc, m_out, _ = probe_version(str(managed_bin))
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
                e_rc, e_out, _ = probe_version(ext_bin)
                if e_rc == 0:
                    payload = dict(base_payload)
                    payload["available"] = True
                    payload["source"] = "external_binary"
                    payload["version"] = _parse_compose_version_output(e_out)
                    payload["binaryPath"] = ext_bin
                    return payload, [ext_bin], ""

        return base_payload, None, native_err

    def detect_compose_engine(self, *, force: bool = False) -> dict[str, Any]:
        payload, _, _ = self._probe_compose_engine(force=force)
        if force:
            self.invalidate_overview_cache()
        return payload

    @staticmethod
    def _build_compose_engine_confirm_error(
        *,
        url: str,
        sha256: str,
        trust_source: str,
        final_url: str | None = None,
        previous_confirmed_sha256: str | None = None,
    ) -> HostPrivilegeConfirmationRequired:
        is_user_sha = trust_source == "host_privileged_user_sha256"
        items = [
            f"下载地址: {final_url or url}",
            (f"用户预期 SHA-256: {sha256}" if is_user_sha else f"实测落盘 SHA-256: {sha256}"),
            (
                "信任级别: host_privileged_user_sha256（仅校验下载一致性，不能独立证明发布者可信）"
                if is_user_sha
                else "信任级别: host_privileged_recorded_sha256（自动记录落盘指纹防篡改，不验证发布者真实性）"
            ),
        ]
        if not is_user_sha and previous_confirmed_sha256:
            items.append(
                f"注意：本次重新下载得到的实测摘要与此前确认值 ({previous_confirmed_sha256}) 不一致，已中止执行并要求重新确认"
            )
        title = (
            "安装非官方摘要的自定义 Compose 二进制（用户提供 SHA-256）"
            if is_user_sha
            else "安装非官方摘要的自定义 Compose 二进制（自动记录实际 SHA-256）"
        )
        extra: dict[str, Any] = {
            "sourceMode": "custom",
            "url": url,
            "digestTrustSource": trust_source,
        }
        if is_user_sha:
            extra["requestedSha256"] = sha256
        else:
            extra["actualSha256"] = sha256
            if previous_confirmed_sha256:
                extra["previousConfirmedSha256"] = previous_confirmed_sha256
            if final_url:
                extra["finalUrl"] = final_url
        return HostPrivilegeConfirmationRequired(
            "该自定义 Compose 二进制未匹配项目官方可信摘要，请确认高风险宿主机可执行文件来源后继续安装",
            findings=[
                {
                    "category": "custom_compose_binary",
                    "title": title,
                    "summary": "在宿主机安装并执行非官方锁定 SHA-256 的 Compose 二进制属于宿主级权限能力；撤销宿主级授权后将立即禁止继续使用。",
                    "items": items,
                    "highRisk": True,
                }
            ],
            warning=HOST_PRIVILEGE_BOUNDARY_WARNING,
            action_kind="compose_engine_install",
            extra=extra,
        )

    def _validate_compose_install_request(
        self,
        *,
        source_mode: str,
        custom_url: str,
        expected_sha256: str,
        confirm_host_privilege: bool,
        confirmed_sha256: str = "",
    ) -> tuple[str, str, str | None, str | None]:
        mode = (source_mode or "official").strip().lower()
        if mode not in ("official", "custom"):
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_SOURCE_MODE",
                "安装源模式仅支持 official 或 custom",
                int(HTTPStatus.BAD_REQUEST),
            )
        target_url = (custom_url or "").strip()
        if mode == "official" and not target_url:
            return mode, DEFAULT_COMPOSE_ARM64_URL, DEFAULT_COMPOSE_ARM64_SHA256, None
        mode = "custom"
        validate_compose_download_url(target_url, resolve_dns=False)
        requested_sha256 = normalize_optional_sha256(expected_sha256)
        norm_confirmed_sha = normalize_optional_sha256(confirmed_sha256)
        if requested_sha256 is not None and requested_sha256.lower() not in self._trusted_compose_sha256s:
            if not self.is_host_privilege_enabled():
                raise SecurityBoundaryError(
                    "COMPOSE_UNTRUSTED_DIGEST",
                    "普通编排模式仅允许安装匹配项目官方可信 SHA-256 的 Compose 镜像源二进制（其他来源或自定义版本须先通过 root SSH 开启宿主级权限模式）",
                    int(HTTPStatus.FORBIDDEN),
                )
            if not confirm_host_privilege:
                raise self._build_compose_engine_confirm_error(
                    url=target_url,
                    sha256=requested_sha256.lower(),
                    trust_source="host_privileged_user_sha256",
                )
        return mode, target_url, requested_sha256, norm_confirmed_sha

    def _download_compose_candidate(
        self, target_url: str, tmp_bin: Path, op_id: str, source_detail: str, expected_sha256: str | None,
    ) -> tuple[str, int, str]:
        def report_progress(done: int, total: int | None) -> None:
            detail = f"{source_detail} · 已下载 {format_progress_bytes(done)}"
            percent = None
            if total:
                percent = round(min(99.0, done * 100.0 / total), 1)
                detail += f" / {format_progress_bytes(total)} ({percent:.0f}%)"
            self._update_operation_progress(
                op_id, stage="下载 Compose 二进制",
                progress_mode="determinate" if percent is not None else "indeterminate",
                percent=percent, detail=detail,
            )

        self._update_operation_progress(
            op_id, stage="下载 Compose 二进制", progress_mode="indeterminate", detail=source_detail,
        )
        if self._compose_downloader is None:
            received_sha, size, final_url = download_compose_binary_to_file(
                target_url, tmp_bin, MAX_COMPOSE_DOWNLOAD_BYTES,
                dns_resolver=self._compose_dns_resolver, progress_cb=report_progress,
            )
        else:
            received_sha, size, final_url = self._compose_downloader(target_url, tmp_bin, MAX_COMPOSE_DOWNLOAD_BYTES)

        self._update_operation_progress(
            op_id, stage="校验 SHA-256 与 ELF64 架构头", progress_mode="indeterminate", detail=source_detail,
        )
        on_disk_sha = _sha256_regular_file(tmp_bin, MAX_COMPOSE_DOWNLOAD_BYTES)
        if on_disk_sha != received_sha.lower() or (expected_sha256 is not None and on_disk_sha != expected_sha256):
            raise SecurityBoundaryError(
                "COMPOSE_SHA256_MISMATCH", "下载的 Compose 二进制未通过 SHA-256 校验", int(HTTPStatus.BAD_REQUEST),
            )
        return on_disk_sha, size, final_url

    def install_compose_engine(
        self,
        *,
        source_mode: str = "official",
        custom_url: str = "",
        expected_sha256: str = "",
        confirm_host_privilege: bool = False,
        confirmed_sha256: str = "",
        _operation_id: str | None = None,
        _lock_held: bool = False,
    ) -> dict[str, Any]:
        mode, target_url, requested_sha256, norm_confirmed_sha = self._validate_compose_install_request(
            source_mode=source_mode,
            custom_url=custom_url,
            expected_sha256=expected_sha256,
            confirm_host_privilege=confirm_host_privilege,
            confirmed_sha256=confirmed_sha256,
        )

        if not _lock_held:
            acquired = self._compose_engine_lock.acquire(blocking=False)
            if not acquired:
                active_view = self._find_active_operation(kinds=("compose_engine_install",))
                raise OperationConflictError(
                    "COMPOSE_ENGINE_BUSY",
                    "当前已有 Compose 引擎安装或卸载任务正在执行，请稍后再试",
                    int(HTTPStatus.TOO_MANY_REQUESTS),
                    active_operation=active_view,
                )

        op_id = _operation_id
        owns_op = False
        tmp_bin: Path | None = None
        result = None
        failure = None
        try:
            if op_id is None:
                op_id, _ = self._create_operation(kind="compose_engine_install", target=mode)
                owns_op = True
        except Exception:
            if not _lock_held:
                self._compose_engine_lock.release()
            raise

        try:
            self._update_operation_progress(
                op_id,
                stage="校验下载地址与目录",
                progress_mode="indeterminate",
                detail=f"安装源模式：{mode}",
            )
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
            if mode == "official":
                self._update_operation_progress(
                    op_id, stage="探测 Compose 下载源", progress_mode="indeterminate",
                    detail="正在从 NAS 并发试读 GitHub 和 DaoCloud 的 ARM64 安装文件",
                )
                candidates = select_compose_download_sources(dns_resolver=self._compose_dns_resolver)
            else:
                candidates = [target_url]

            failure_notes: list[str] = []
            for target_url in candidates:
                source_name = COMPOSE_DOWNLOAD_SOURCES[target_url] if mode == "official" else "自定义地址"
                source_detail = (f"下载源：{source_name}" if not failure_notes
                                 else "；".join([*failure_notes, f"已切换至 {source_name}"]))
                try:
                    on_disk_sha, downloaded_bytes, final_url = self._download_compose_candidate(
                        target_url, tmp_bin, op_id, source_detail, requested_sha256,
                    )
                    break
                except SecurityBoundaryError as exc:
                    if mode != "official" or exc.code not in {
                        "COMPOSE_DOWNLOAD_FAILED", "COMPOSE_DOWNLOAD_TOO_LARGE", "COMPOSE_TLS_VERIFY_FAILED",
                        "COMPOSE_SHA256_MISMATCH", "SSRF_DOWNLOAD_DENIED", "INVALID_COMPOSE_URL",
                    }:
                        raise
                    failure_notes.append(f"{source_name} 下载失败：{exc.message}")
                    if target_url == candidates[-1]:
                        raise SecurityBoundaryError(exc.code, "；".join(failure_notes), exc.status) from exc
                    tmp_bin.unlink(missing_ok=True)

            if on_disk_sha in self._trusted_compose_sha256s:
                digest_trust_source = "official_trusted"
            elif mode == "custom" and requested_sha256 is not None:
                if not self.is_host_privilege_enabled():
                    raise SecurityBoundaryError(
                        "HOST_PRIVILEGE_REQUIRED",
                        "宿主级权限模式已关闭或被撤销，已中止安装并清理临时文件",
                        int(HTTPStatus.FORBIDDEN),
                    )
                digest_trust_source = "host_privileged_user_sha256"
            else:
                if mode == "official" or not self.is_host_privilege_enabled():
                    raise SecurityBoundaryError(
                        "COMPOSE_SHA256_MISMATCH",
                        "下载的 Compose 二进制未通过官方可信 SHA-256 校验，已中止安装并清理临时文件",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                verify_elf64_aarch64_binary(tmp_bin)
                if (
                    not confirm_host_privilege
                    or norm_confirmed_sha is None
                    or not hmac.compare_digest(on_disk_sha, norm_confirmed_sha)
                ):
                    raise self._build_compose_engine_confirm_error(
                        url=target_url,
                        sha256=on_disk_sha,
                        trust_source="host_privileged_recorded_sha256",
                        final_url=final_url,
                        previous_confirmed_sha256=(
                            norm_confirmed_sha
                            if (confirm_host_privilege and norm_confirmed_sha is not None)
                            else None
                        ),
                    )
                digest_trust_source = "host_privileged_recorded_sha256"

            verify_elf64_aarch64_binary(tmp_bin)
            os.chmod(tmp_bin, 0o755)

            if digest_trust_source != "official_trusted" and not self.is_host_privilege_enabled():
                raise SecurityBoundaryError(
                    "HOST_PRIVILEGE_REQUIRED",
                    "宿主级权限模式已在执行冒烟检查前关闭或撤销，已中止执行非官方 Compose 二进制",
                    int(HTTPStatus.FORBIDDEN),
                )

            self._update_operation_progress(
                op_id,
                stage="冒烟验证并原子落盘",
                progress_mode="indeterminate",
                detail=f"{source_detail} · 正在验证 Compose 版本",
            )
            smoke_rc, smoke_out, smoke_err = self.cmd_runner([str(tmp_bin), "version"], 15.0)
            if smoke_rc != 0:
                detail = (smoke_err or smoke_out or "").strip()[:200]
                raise SecurityBoundaryError(
                    "COMPOSE_ENGINE_SMOKE_FAILED",
                    f"受管 Compose 二进制冒烟检查失败（version 退出码 {smoke_rc}）{f': {detail}' if detail else ''}",
                    int(HTTPStatus.UNPROCESSABLE_ENTITY),
                )

            with self._managed_probe_lock:
                if digest_trust_source != "official_trusted" and not self.is_host_privilege_enabled():
                    raise SecurityBoundaryError(
                        "HOST_PRIVILEGE_REQUIRED",
                        "宿主级权限模式已在落盘前关闭或撤销，已中止写入非官方 Compose 二进制",
                        int(HTTPStatus.FORBIDDEN),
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
                        "digestTrustSource": digest_trust_source,
                        "bytes": int(downloaded_bytes),
                        "version": installed_ver,
                        "binaryPath": str(managed_bin),
                        "installedAtMs": int(self.wall_clock() * 1000),
                    },
                    mode=0o600,
                )
                self._compose_probe_cache = None
            self.invalidate_overview_cache()
            engine_status = self.detect_compose_engine()
            self._update_operation_progress(op_id, detail=f"{source_detail} · 已通过 SHA-256、架构和版本验证")
            result = {
                "ok": True,
                "composeEngine": engine_status,
                "installedVersion": installed_ver,
                "sha256": on_disk_sha,
                "digestTrustSource": digest_trust_source,
                "bytes": int(downloaded_bytes),
                "operationId": op_id,
                "operationStatus": "succeeded",
            }
            return result
        except Exception as exc:
            failure = exc
            raise
        finally:
            if tmp_bin is not None:
                try:
                    if not tmp_bin.is_symlink():
                        tmp_bin.unlink(missing_ok=True)
                except OSError:
                    pass
            if not _lock_held:
                self._compose_engine_lock.release()
            if owns_op:
                if failure is not None:
                    self._finish_operation_error(op_id, failure)
                elif result is not None:
                    self._finish_operation_success(op_id, result)

    def start_compose_engine_install_operation(
        self,
        *,
        source_mode: str = "official",
        custom_url: str = "",
        expected_sha256: str = "",
        confirm_host_privilege: bool = False,
        confirmed_sha256: str = "",
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        mode, _, _, _ = self._validate_compose_install_request(
            source_mode=source_mode,
            custom_url=custom_url,
            expected_sha256=expected_sha256,
            confirm_host_privilege=confirm_host_privilege,
            confirmed_sha256=confirmed_sha256,
        )
        if not self._compose_engine_lock.acquire(blocking=False):
            active_view = self._find_active_operation(kinds=("compose_engine_install",))
            raise OperationConflictError(
                "COMPOSE_ENGINE_BUSY",
                "当前已有 Compose 引擎安装或卸载任务正在执行，请稍后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        return self._run_tracked_operation(
            kind="compose_engine_install",
            target=mode,
            wait_timeout_sec=wait_timeout_sec,
            release_slot=self._compose_engine_lock.release,
            runner_fn=lambda op_id: self.install_compose_engine(
                source_mode=mode,
                custom_url=custom_url,
                expected_sha256=expected_sha256,
                confirm_host_privilege=confirm_host_privilege,
                confirmed_sha256=confirmed_sha256,
                _operation_id=op_id,
                _lock_held=True,
            ),
        )

    def uninstall_compose_engine(self) -> dict[str, Any]:
        acquired = self._compose_engine_lock.acquire(blocking=False)
        if not acquired:
            active_view = self._find_active_operation(kinds=("compose_engine_install",))
            raise OperationConflictError(
                "COMPOSE_ENGINE_BUSY",
                "当前已有 Compose 引擎安装或卸载任务正在执行，请稍后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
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
            with self._managed_probe_lock:
                managed_bin.unlink()
                if not self.compose_meta_file.is_symlink():
                    self.compose_meta_file.unlink(missing_ok=True)
                self._compose_probe_cache = None
            self.invalidate_overview_cache()
            return {
                "ok": True,
                "removed": True,
                "composeEngine": self.detect_compose_engine(),
            }
        finally:
            self._compose_engine_lock.release()

    def _resource_cli(self, *args: str) -> str:
        rc, out, err = self.cmd_runner([self.docker_bin, *args], 15.0)
        if rc == 0:
            return out
        kind = args[0]
        message = err.lower()
        if kind in ("volume", "network") and args[1] == "inspect" and (
            f"no such {kind}" in message or ("not found" in message and kind in message)
        ):
            raise SecurityBoundaryError("DOCKER_RESOURCE_DISAPPEARED", "资源清单已变化，请刷新后再试", 409)
        if kind == "volume" and "volume is in use" in message:
            raise SecurityBoundaryError("VOLUME_IN_USE", "存储卷仍被容器占用，请刷新占用列表", 409)
        if kind == "network" and ("active endpoints" in message or "is in use" in message):
            raise SecurityBoundaryError("NETWORK_IN_USE", "网络仍有连接，请刷新占用列表", 409)
        if kind == "network" and "already exists" in message:
            raise SecurityBoundaryError("NETWORK_ALREADY_EXISTS", "同名网络已存在", 409)
        raise classify_docker_cli_error(err)

    def _inspect_resources(self, kind: str) -> list[dict[str, Any]]:
        # Inspect networks by full ID: Docker permits multiple networks with the same name.
        list_args = ["--no-trunc"] if kind == "network" else []
        for attempt in range(2):
            refs = self._resource_cli(kind, "ls", "-q", *list_args).splitlines()
            if not refs:
                return []
            try:
                out = self._resource_cli(kind, "inspect", "--", *refs)
                break
            except SecurityBoundaryError as exc:
                if attempt or exc.code != "DOCKER_RESOURCE_DISAPPEARED":
                    raise
        try:
            rows = json.loads(out)
            if not isinstance(rows, list) or len(rows) != len(refs) or not all(isinstance(row, dict) for row in rows):
                raise ValueError
            return rows
        except ValueError as exc:
            raise SecurityBoundaryError("INVALID_DOCKER_INVENTORY", "Docker 返回的卷或网络清单不完整", 502) from exc

    def list_storage_topology(
        self,
        *kinds: str,
        container_rows: list[dict[str, Any]] | None = None,
        container_inspect: Mapping[str, dict[str, Any]] | _ContainerInspectResult | None = None,
        pre_inspected_inventory: Mapping[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        inventory = {
            kind: (
                pre_inspected_inventory[kind]
                if pre_inspected_inventory is not None and kind in pre_inspected_inventory
                else self._inspect_resources(kind)
            )
            for kind in kinds
        }
        result: dict[str, list[dict[str, Any]]] = {kind + "s": [] for kind in kinds}
        if not any(inventory.values()):
            return result

        rows = self._container_rows() if container_rows is None else container_rows
        containers = {row["ID"]: row for row in rows}
        # The display columns of 'docker ps' flatten bind paths and named mounts into
        # a comma-separated string. Inspect only attachments, including stopped containers.
        volume_users: dict[str, set[str]] = {}
        network_users: dict[str, set[str]] = {}
        protected_names: set[str] = set()
        if containers:
            if isinstance(container_inspect, _ContainerInspectResult):
                if container_inspect.strict_error is not None:
                    raise container_inspect.strict_error
                attachments = container_inspect.items
            elif container_inspect is not None:
                attachments = container_inspect
            else:
                attachments = self._inspect_containers_snapshot(list(containers), strict=True)
            try:
                if attachments is None:
                    raise ValueError("missing container inspection snapshot")
                for cid, row in containers.items():
                    item = attachments[cid]
                    names = _parse_docker_names(row["Names"])
                    name = names[0] if names else cid
                    if any(is_protected_container_name(alias) for alias in names):
                        protected_names.add(name)
                    for mount in item["mounts"] or []:
                        if mount["Type"] == "volume":
                            volume_users.setdefault(mount["Name"], set()).add(name)
                    for network, endpoint in (item["networks"] or {}).items():
                        # A stopped container can retain just the network name.
                        ref = (endpoint or {}).get("NetworkID") or network
                        network_users.setdefault(ref, set()).add(name)
            except (KeyError, TypeError, ValueError) as exc:
                raise SecurityBoundaryError("INVALID_DOCKER_INVENTORY", "Docker 返回的容器占用清单不完整", 502) from exc

        for vol in inventory.get("volume", []):
            name = vol["Name"]
            users = volume_users.get(name, set())
            protected = bool(users & protected_names)
            result["volumes"].append({
                "name": name, "driver": vol["Driver"], "mountpoint": vol.get("Mountpoint") or "",
                "scope": vol.get("Scope") or "", "createdAt": vol.get("CreatedAt") or "",
                "labels": vol.get("Labels") or {}, "inUse": bool(users), "containers": sorted(users),
                "protected": protected, "protectedReason": "原厂容器 miot_central 使用此卷" if protected else "",
            })
        for net in inventory.get("network", []):
            name, nid = net["Name"], net["Id"]
            users = network_users.get(nid, set()) | network_users.get(name, set())
            # Network inspect also lists endpoints which were attached after the ps snapshot.
            users.update(entry["Name"] for entry in (net.get("Containers") or {}).values() if entry.get("Name"))
            reason = ""
            if name in SYSTEM_NETWORK_NAMES or net.get("Ingress"):
                reason = "Docker 或 NAS 系统网络"
            elif users & protected_names or any(is_protected_container_name(user) for user in users):
                reason = "原厂容器 miot_central 连接此网络"
            ipam = (net.get("IPAM") or {}).get("Config") or []
            config = next((block for block in ipam if ":" not in (block.get("Subnet") or "")), ipam[0] if ipam else {})
            result["networks"].append({
                "id": nid, "name": name, "driver": net["Driver"], "scope": net.get("Scope") or "",
                "subnet": config.get("Subnet") or "", "gateway": config.get("Gateway") or "",
                "internal": bool(net.get("Internal")), "containers": sorted(users), "inUse": bool(users),
                "protected": bool(reason), "protectedReason": reason,
            })
        return result

    def create_volume(self, name: str) -> dict[str, Any]:
        if not NAMED_VOLUME_RE.fullmatch(name):
            raise SecurityBoundaryError("INVALID_VOLUME_NAME", "存储卷名称格式无效", 400)
        # Docker volume create is idempotent; serialize our check/create so two hub
        # requests cannot both report that they created the same volume.
        with self._lock:
            try:
                if name in self._resource_cli("volume", "ls", "-q").splitlines():
                    raise SecurityBoundaryError("VOLUME_ALREADY_EXISTS", "同名存储卷已存在", 409)
                self._resource_cli("volume", "create", "--", name)
                volumes = self.list_storage_topology("volume")["volumes"]
            finally:
                self.invalidate_overview_cache()
        return {"ok": True, "volume": next(v for v in volumes if v["name"] == name), "volumes": volumes}

    def create_network(self, name: str, driver: str, subnet: str, gateway: str, internal: bool) -> dict[str, Any]:
        if not NAMED_VOLUME_RE.fullmatch(name) or name in SYSTEM_NETWORK_NAMES:
            raise SecurityBoundaryError("INVALID_NETWORK_NAME", "网络名称无效或为系统保留名", 400)
        if driver != "bridge":
            raise SecurityBoundaryError("UNSUPPORTED_NETWORK_DRIVER", "仅支持创建 bridge 网络", 400)
        args = ["network", "create", "--driver", driver]
        cidr = None
        if subnet:
            try:
                cidr = ipaddress.IPv4Network(subnet)
                if "/" not in subnet or not subnet.split("/", 1)[1].isdecimal():
                    raise ValueError
            except ValueError as exc:
                raise SecurityBoundaryError("INVALID_NETWORK_SUBNET", "子网必须为有效的 IPv4 CIDR 网段", 400) from exc
            args.extend(["--subnet", str(cidr)])
        if gateway:
            try:
                address = ipaddress.IPv4Address(gateway)
                if cidr is None or address not in cidr:
                    raise ValueError
            except ValueError as exc:
                raise SecurityBoundaryError("INVALID_NETWORK_GATEWAY", "网关必须为指定 IPv4 子网内的地址", 400) from exc
            args.extend(["--gateway", str(address)])
        if internal:
            args.append("--internal")
        with self._lock:
            try:
                if name in self._resource_cli("network", "ls", "--format", "{{.Name}}").splitlines():
                    raise SecurityBoundaryError("NETWORK_ALREADY_EXISTS", "同名网络已存在", 409)
                nid = self._resource_cli(*args, "--", name).strip()
                networks = self.list_storage_topology("network")["networks"]
            finally:
                self.invalidate_overview_cache()
        return {"ok": True, "network": next(n for n in networks if n["id"] == nid), "networks": networks}

    def remove_resource(self, kind: str, field: str, target: str) -> dict[str, Any]:
        if field == "id":
            if not SHA256_HEX_RE.fullmatch(target):
                raise SecurityBoundaryError("INVALID_NETWORK_ID", "请使用清单中完整的网络 ID", 400)
        elif not NAMED_VOLUME_RE.fullmatch(target):
            raise SecurityBoundaryError(f"INVALID_{kind.upper()}_NAME", "资源名称格式无效", 400)
        key = kind + "s"
        with self._lock:
            try:
                matches = [item for item in self.list_storage_topology(kind)[key] if item[field] == target]
                if not matches:
                    raise SecurityBoundaryError(f"{kind.upper()}_NOT_FOUND", "指定的资源不存在", 404)
                if len(matches) > 1:
                    raise SecurityBoundaryError("AMBIGUOUS_NETWORK_NAME", "存在多个同名网络，请使用网络 ID", 409)
                item = matches[0]
                if item["protected"]:
                    raise SecurityBoundaryError(f"PROTECTED_{kind.upper()}", item["protectedReason"], 403)
                if item["inUse"]:
                    raise SecurityBoundaryError(f"{kind.upper()}_IN_USE", "占用容器：" + "、".join(item["containers"]), 409)
                self._resource_cli(kind, "rm", "--", item.get("id", target))
                remaining = self.list_storage_topology(kind)[key]
            finally:
                self.invalidate_overview_cache()
        return {"ok": True, "removed": target, key: remaining}

    def _build_overview_uncached(self, image_sort: str = "pulled_desc") -> dict[str, Any]:
        rows = self._container_rows()
        container_ids = [
            str(item.get("ID") or "").strip()
            for item in rows
            if isinstance(item, dict) and str(item.get("ID") or "").strip()
        ]
        executor = self._get_overview_executor()
        f_stats = executor.submit(self._fetch_container_stats)
        f_inspect = (
            executor.submit(self._probe_containers_snapshot, container_ids, timeout_sec=15.0)
            if container_ids
            else None
        )
        f_images = executor.submit(self._fetch_raw_images_output)
        f_volumes = executor.submit(self._inspect_resources, "volume")
        f_networks = executor.submit(self._inspect_resources, "network")
        f_compose = executor.submit(self.detect_compose_engine)

        ordered_futures = [f for f in (f_inspect, f_stats, f_images, f_volumes, f_networks, f_compose) if f is not None]
        first_error: BaseException | None = None
        for fut in ordered_futures:
            try:
                fut.result()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

        stats_by_name = f_stats.result()
        container_inspect = f_inspect.result() if f_inspect is not None else _ContainerInspectResult(items={})
        raw_images_out = f_images.result()
        volumes_raw = f_volumes.result()
        networks_raw = f_networks.result()
        compose_engine = f_compose.result()

        containers = self.list_containers(
            rows,
            stats_by_name=stats_by_name,
            container_inspect=container_inspect,
        )
        images = self.list_images(
            sort_order=image_sort,
            containers_snapshot=containers,
            raw_images_output=raw_images_out,
        )
        topology = self.list_storage_topology(
            "volume",
            "network",
            container_rows=rows,
            container_inspect=container_inspect,
            pre_inspected_inventory={"volume": volumes_raw, "network": networks_raw},
        )
        stacks = self.list_compose_stacks(containers_snapshot=containers)
        return {
            "ok": True,
            "containers": containers,
            "images": images,
            **topology,
            "composeStacks": stacks,
            "unconfirmedComposeDeployments": self.list_unconfirmed_compose_deployments(),
            "pendingContainerUpgrades": self.list_pending_container_upgrades(
                container_rows=rows,
                container_inspect=container_inspect,
            ),
            "composeEngine": compose_engine,
            "hostPrivilege": self.get_host_privilege_status(),
            "operations": self.list_operations(overview_only=True),
        }

    def get_overview(self, image_sort: str = "pulled_desc") -> dict[str, Any]:
        if image_sort not in VALID_IMAGE_SORTS:
            raise SecurityBoundaryError("INVALID_SORT_ORDER", "不支持的镜像排序方式", int(HTTPStatus.BAD_REQUEST))
        cache_key = (image_sort, bool(self.is_host_privilege_enabled()))
        wait_entry: tuple[threading.Event, list[Any]] | None = None
        done_ev: threading.Event | None = None
        slot: list[Any] | None = None
        my_gen = 0
        with self._overview_cache_lock:
            now = self.monotonic_clock()
            cached = self._overview_cache.get(cache_key)
            if (
                cached is not None
                and self._overview_cache_ttl_sec > 0.0
                and cached[0] == self._overview_generation
                and 0.0 <= (now - cached[1]) < self._overview_cache_ttl_sec
            ):
                cached_payload = copy.deepcopy(cached[2])
                cached_payload["hostPrivilege"] = self.get_host_privilege_status()
                cached_payload["operations"] = self.list_operations(overview_only=True)
                return cached_payload
            inflight = self._overview_inflight.get(cache_key)
            if inflight is not None and inflight[0] == self._overview_generation:
                wait_entry = (inflight[1], inflight[2])
            else:
                my_gen = self._overview_generation
                done_ev = threading.Event()
                slot = [None, None]
                self._overview_inflight[cache_key] = (my_gen, done_ev, slot)

        if wait_entry is not None:
            wait_ev, wait_slot = wait_entry
            wait_ev.wait()
            if wait_slot[1] is not None:
                raise wait_slot[1]
            return copy.deepcopy(wait_slot[0])

        assert done_ev is not None and slot is not None
        try:
            payload = self._build_overview_uncached(image_sort=image_sort)
            slot[0] = payload
            with self._overview_cache_lock:
                cur_inflight = self._overview_inflight.get(cache_key)
                if cur_inflight is not None and cur_inflight[1] is done_ev:
                    self._overview_inflight.pop(cache_key, None)
                if self._overview_generation == my_gen and self._overview_cache_ttl_sec > 0.0:
                    self._overview_cache[cache_key] = (
                        my_gen,
                        self.monotonic_clock(),
                        copy.deepcopy(payload),
                    )
            return copy.deepcopy(payload)
        except BaseException as exc:
            slot[1] = exc
            with self._overview_cache_lock:
                cur_inflight = self._overview_inflight.get(cache_key)
                if cur_inflight is not None and cur_inflight[1] is done_ev:
                    self._overview_inflight.pop(cache_key, None)
            raise
        finally:
            done_ev.set()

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
        for tx in self._load_all_container_upgrade_txs():
            ids = tuple(str(tx.get(k) or "").lower() for k in ("originalContainerId", "newContainerId"))
            reserved = {str(tx.get(k) or "") for k in ("backupContainerName", "containerName")} - {""}
            for target in cleaned_targets:
                matches_id = re.fullmatch(r"[a-fA-F0-9]{4,64}", target) and any(
                    cid.startswith(target.lower()) for cid in ids
                )
                if target in reserved or matches_id:
                    raise SecurityBoundaryError("UPGRADE_RECOVERY_PENDING", "该容器正在升级或等待恢复，请先处理升级事务", 409)
        self._assert_not_protected_target(cleaned_targets, action)
        if action == "restart" and self._targets_include_protected_container(cleaned_targets) and not confirm_protected_restart:
            raise SecurityBoundaryError(
                "PROTECTED_CONTAINER_CONFIRM_REQUIRED",
                "重启小米 NAS 核心守护容器 miot_central 属于高影响操作，须由机主明确确认（confirmProtectedRestart: true）后方可执行",
                int(HTTPStatus.CONFLICT),
            )

        docker_verb = "rm" if action == "remove" else action
        try:
            rc, _, err = self.cmd_runner([self.docker_bin, docker_verb, *cleaned_targets], 30.0)
            if rc != 0:
                sec_err = classify_docker_cli_error(err)
                _dk_log(
                    logging.WARNING,
                    "container_action_failed",
                    action=action,
                    count=len(cleaned_targets),
                    error_code=sec_err.code,
                )
                raise sec_err
            _dk_log(
                logging.INFO,
                "container_action_ok",
                action=action,
                count=len(cleaned_targets),
                persist=(action == "remove"),
            )
            return {"ok": True, "action": action, "targets": cleaned_targets, "containers": self.list_containers()}
        finally:
            self.invalidate_overview_cache()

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
        try:
            rc, _, err = self.cmd_runner([self.docker_bin, "update", f"--restart={policy}", target], 15.0)
            if rc != 0:
                raise classify_docker_cli_error(err)
            return {"ok": True, "containerId": target, "restartPolicy": policy}
        finally:
            self.invalidate_overview_cache()

    _MIN_MEMORY_LIMIT_BYTES = 16 * 1024 * 1024
    _MAX_MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024 * 1024
    _MIN_CPU_LIMIT_CORES = 0.05
    _MAX_CPU_LIMIT_CORES = 128.0
    _ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    _DEVICE_SPEC_RE = re.compile(r"^(/[^:\x00-\x1f\x7f]+):(/[^:\x00-\x1f\x7f]+)(?::([rwm]{1,3}))?$")

    @classmethod
    def _validate_resource_limits(
        cls,
        cpu_limit_cores: float | int | None,
        memory_limit_bytes: int | float | None,
        *,
        require_at_least_one: bool = False,
    ) -> tuple[float | None, int | None]:
        if require_at_least_one and cpu_limit_cores is None and memory_limit_bytes is None:
            raise SecurityBoundaryError(
                "INVALID_RESOURCE_LIMIT",
                "请至少指定一项 CPU 或内存限制参数（传入 0 表示取消对应限制）",
                int(HTTPStatus.BAD_REQUEST),
            )
        norm_cpu: float | None = None
        if cpu_limit_cores is not None:
            if isinstance(cpu_limit_cores, bool) or not isinstance(cpu_limit_cores, (int, float)):
                raise SecurityBoundaryError(
                    "INVALID_RESOURCE_LIMIT",
                    "CPU 核数限制必须为数字（0 表示不限制）",
                    int(HTTPStatus.BAD_REQUEST),
                )
            cpu_val = float(cpu_limit_cores)
            if not math.isfinite(cpu_val) or cpu_val < 0:
                raise SecurityBoundaryError(
                    "INVALID_RESOURCE_LIMIT",
                    "CPU 核数限制不能为负数或非有限数值",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if cpu_val == 0:
                norm_cpu = 0.0
            elif cpu_val < cls._MIN_CPU_LIMIT_CORES or cpu_val > cls._MAX_CPU_LIMIT_CORES:
                raise SecurityBoundaryError(
                    "INVALID_RESOURCE_LIMIT",
                    f"CPU 核数限制须在 {cls._MIN_CPU_LIMIT_CORES} 至 {int(cls._MAX_CPU_LIMIT_CORES)} 核之间，或传 0 取消限制",
                    int(HTTPStatus.BAD_REQUEST),
                )
            else:
                norm_cpu = round(cpu_val, 4)

        norm_mem: int | None = None
        if memory_limit_bytes is not None:
            if isinstance(memory_limit_bytes, bool) or not isinstance(memory_limit_bytes, (int, float)):
                raise SecurityBoundaryError(
                    "INVALID_RESOURCE_LIMIT",
                    "内存限制必须为字节整数（0 表示不限制）",
                    int(HTTPStatus.BAD_REQUEST),
                )
            mem_float = float(memory_limit_bytes)
            if not math.isfinite(mem_float) or mem_float < 0 or mem_float != math.floor(mem_float):
                raise SecurityBoundaryError(
                    "INVALID_RESOURCE_LIMIT",
                    "内存限制必须为非负整数（单位：字节，0 表示不限制）",
                    int(HTTPStatus.BAD_REQUEST),
                )
            mem_val = int(mem_float)
            if mem_val == 0:
                norm_mem = 0
            elif mem_val < cls._MIN_MEMORY_LIMIT_BYTES or mem_val > cls._MAX_MEMORY_LIMIT_BYTES:
                raise SecurityBoundaryError(
                    "INVALID_RESOURCE_LIMIT",
                    "内存限制最小为 16 MiB（16777216 字节），最大 1 TiB，或传 0 取消限制",
                    int(HTTPStatus.BAD_REQUEST),
                )
            else:
                norm_mem = mem_val

        return norm_cpu, norm_mem

    def update_container_resources(
        self,
        *,
        container_id: str,
        cpu_limit_cores: float | int | None = None,
        memory_limit_bytes: int | float | None = None,
    ) -> dict[str, Any]:
        target = self._validate_container_ref(container_id)
        if self._targets_include_protected_container([target]):
            raise SecurityBoundaryError(
                "PROTECTED_CONTAINER",
                "系统核心容器 miot_central 禁止修改实时 CPU 或内存限制",
                int(HTTPStatus.FORBIDDEN),
            )
        norm_cpu, norm_mem = self._validate_resource_limits(
            cpu_limit_cores,
            memory_limit_bytes,
            require_at_least_one=True,
        )
        cmd = [self.docker_bin, "update"]
        if norm_cpu is not None:
            cpu_arg = "0" if norm_cpu == 0 else f"{norm_cpu:g}"
            cmd.append(f"--cpus={cpu_arg}")
        if norm_mem is not None:
            if norm_mem == 0:
                cmd.extend(["--memory=0", "--memory-swap=0"])
            else:
                cmd.extend([f"--memory={norm_mem}", f"--memory-swap={norm_mem}"])
        cmd.append(target)
        try:
            rc, _, err = self.cmd_runner(cmd, 15.0)
            if rc != 0:
                raise classify_docker_cli_error(err)
            _dk_log(
                logging.INFO,
                "container_resources_updated",
                target=target,
                cpu_limit_cores=norm_cpu,
                memory_limit_bytes=norm_mem,
            )
            return {
                "ok": True,
                "containerId": target,
                "cpuLimitCores": norm_cpu if norm_cpu is not None else 0,
                "memoryLimitBytes": norm_mem if norm_mem is not None else 0,
                "containers": self.list_containers(),
            }
        finally:
            self.invalidate_overview_cache()

    @classmethod
    def _validate_standalone_container_name(cls, raw_name: str) -> str:
        name = str(raw_name or "").strip().lstrip("/")
        if not name or not CONTAINER_ID_OR_NAME_RE.fullmatch(name):
            raise SecurityBoundaryError(
                "INVALID_CONTAINER_NAME",
                "容器名称仅允许字母、数字、点、下划线和连字符，且须以字母或数字开头（1–128 字符）",
                int(HTTPStatus.BAD_REQUEST),
            )
        if is_protected_container_name(name):
            raise SecurityBoundaryError(
                "PROTECTED_CONTAINER",
                "禁止使用受保护的系统核心容器名 miot_central",
                int(HTTPStatus.FORBIDDEN),
            )
        if BACKUP_NAME_MARKER in name:
            raise SecurityBoundaryError(
                "INVALID_CONTAINER_NAME",
                "容器名称不能包含系统保留升级备份标记",
                int(HTTPStatus.BAD_REQUEST),
            )
        return name

    @classmethod
    def _validate_standalone_image_ref(cls, raw_image: str) -> str:
        image = str(raw_image or "").strip()
        if not image or image.startswith("-") or not IMAGE_REF_RE.fullmatch(image):
            raise SecurityBoundaryError(
                "INVALID_IMAGE_REF",
                "镜像名称或标签格式非法",
                int(HTTPStatus.BAD_REQUEST),
            )
        return image

    def _validate_and_build_standalone_spec(
        self,
        *,
        name: str,
        image: str,
        ports: Any = None,
        mounts: Any = None,
        env: Any = None,
        network: str = "bridge",
        restart_policy: str = "unless-stopped",
        cpu_limit_cores: float | int | None = None,
        memory_limit_bytes: int | float | None = None,
        privileged: bool = False,
        devices: Any = None,
        confirm_host_privilege: bool = False,
        action_kind: str = "container_create",
        base_body: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any], bool]:
        """Validate standalone container inputs and build a Docker Engine v1.41 create payload."""
        clean_name = self._validate_standalone_container_name(name)
        clean_image = self._validate_standalone_image_ref(image)

        clean_policy = str(restart_policy or "no").strip() or "no"
        if clean_policy not in VALID_RESTART_POLICIES:
            raise SecurityBoundaryError(
                "INVALID_RESTART_POLICY",
                "重启策略仅允许 no / always / unless-stopped / on-failure",
                int(HTTPStatus.BAD_REQUEST),
            )

        norm_cpu, norm_mem = self._validate_resource_limits(
            cpu_limit_cores,
            memory_limit_bytes,
            require_at_least_one=False,
        )

        host_priv_enabled = self.host_privilege.is_enabled()
        collector = _HostPrivilegeFindingsCollector()

        # Network validation
        clean_net = str(network or "bridge").strip() or "bridge"
        if clean_net.lower().startswith("container:"):
            target_net_ref = clean_net.split(":", 1)[1].strip()
            if is_protected_container_name(target_net_ref):
                raise SecurityBoundaryError(
                    "PROTECTED_CONTAINER",
                    "禁止接入系统核心容器 miot_central 的网络命名空间",
                    int(HTTPStatus.FORBIDDEN),
                )
            raise SecurityBoundaryError(
                "INVALID_NETWORK_MODE",
                "单容器向导不支持共享其他容器网络命名空间",
                int(HTTPStatus.BAD_REQUEST),
            )
        if clean_net == "host":
            if not host_priv_enabled:
                raise SecurityBoundaryError(
                    "HOST_NETWORK_DENIED",
                    "普通模式下禁止使用 host 宿主机网络模式，请改用 bridge 或先开启宿主级权限模式",
                    int(HTTPStatus.FORBIDDEN),
                )
            collector.add("host_namespaces", f"{clean_name}: network_mode=host（直接使用宿主机网络栈）", high_risk=True)
        elif clean_net not in ("bridge", "none", "default") and not NAMED_VOLUME_RE.fullmatch(clean_net):
            raise SecurityBoundaryError(
                "INVALID_NETWORK_MODE",
                f"网络名称格式非法: {clean_net}",
                int(HTTPStatus.BAD_REQUEST),
            )

        # Privileged validation
        if not isinstance(privileged, bool):
            raise SecurityBoundaryError("INVALID_FIELD_TYPE", "字段 privileged 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
        if privileged:
            if not host_priv_enabled:
                raise SecurityBoundaryError(
                    "PRIVILEGED_CONTAINER_DENIED",
                    "普通模式下禁止创建特权容器（privileged=true），请先在 root SSH 批准宿主级权限模式",
                    int(HTTPStatus.FORBIDDEN),
                )
            collector.add("privileged", f"{clean_name}: privileged=true（授予宿主机内核级特权模式）", high_risk=True)

        # Devices validation
        engine_devices: list[dict[str, str]] = []
        if devices is not None:
            if not isinstance(devices, list):
                raise SecurityBoundaryError("INVALID_FIELD_TYPE", "字段 devices 必须为数组", int(HTTPStatus.BAD_REQUEST))
            if len(devices) > 32:
                raise SecurityBoundaryError("INVALID_DEVICE_SPEC", "设备直通数量不能超过 32 项", int(HTTPStatus.BAD_REQUEST))
            if devices and not host_priv_enabled:
                raise SecurityBoundaryError(
                    "DEVICE_PASSTHROUGH_DENIED",
                    "普通模式下禁止宿主机硬件设备直通，请先开启宿主级权限模式",
                    int(HTTPStatus.FORBIDDEN),
                )
            for raw_dev in devices:
                if not isinstance(raw_dev, str):
                    raise SecurityBoundaryError("INVALID_DEVICE_SPEC", "设备直通项必须为字符串", int(HTTPStatus.BAD_REQUEST))
                m = self._DEVICE_SPEC_RE.fullmatch(raw_dev.strip())
                if not m:
                    raise SecurityBoundaryError(
                        "INVALID_DEVICE_SPEC",
                        f"设备直通格式非法（应为 /dev/xxx:/dev/xxx[:rwm]）: {raw_dev}",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                host_dev, cont_dev, perms = m.group(1), m.group(2), m.group(3) or "rwm"
                _assert_not_protected_host_path(host_dev, self.sandbox, allow_host_privilege=True)
                engine_devices.append(
                    {"PathOnHost": host_dev, "PathInContainer": cont_dev, "CgroupPermissions": perms}
                )
                collector.add("devices", f"{clean_name}: {host_dev} -> {cont_dev} ({perms})", high_risk=True)

        # Ports validation
        exposed_ports: dict[str, dict[str, Any]] = {}
        port_bindings: dict[str, list[dict[str, str]]] = {}
        if ports is not None:
            if not isinstance(ports, list):
                raise SecurityBoundaryError("INVALID_FIELD_TYPE", "字段 ports 必须为数组", int(HTTPStatus.BAD_REQUEST))
            if len(ports) > 64:
                raise SecurityBoundaryError("INVALID_PORT_SPEC", "端口映射数量不能超过 64 项", int(HTTPStatus.BAD_REQUEST))
            for item in ports:
                if not isinstance(item, dict):
                    raise SecurityBoundaryError("INVALID_PORT_SPEC", "端口映射项必须为对象", int(HTTPStatus.BAD_REQUEST))
                raw_cport = item.get("containerPort")
                if isinstance(raw_cport, bool) or not isinstance(raw_cport, int) or not (1 <= raw_cport <= 65535):
                    raise SecurityBoundaryError(
                        "INVALID_PORT_SPEC",
                        "容器端口（containerPort）必须为 1–65535 之间的整数",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                proto = str(item.get("protocol") or "tcp").strip().lower()
                if proto not in ("tcp", "udp"):
                    raise SecurityBoundaryError(
                        "INVALID_PORT_SPEC",
                        "端口协议仅允许 tcp 或 udp",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                raw_hport = item.get("hostPort")
                host_port_str = ""
                if raw_hport is not None and raw_hport != "":
                    if isinstance(raw_hport, bool) or not isinstance(raw_hport, int) or not (1 <= raw_hport <= 65535):
                        raise SecurityBoundaryError(
                            "INVALID_PORT_SPEC",
                            "宿主机端口（hostPort）必须为 1–65535 之间的整数或留空",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    host_port_str = str(raw_hport)
                host_ip = str(item.get("hostIp") or "").strip()
                if host_ip:
                    try:
                        ipaddress.ip_address(host_ip)
                    except ValueError as exc:
                        raise SecurityBoundaryError(
                            "INVALID_PORT_SPEC",
                            f"宿主机监听地址格式非法: {host_ip}",
                            int(HTTPStatus.BAD_REQUEST),
                        ) from exc
                key = f"{raw_cport}/{proto}"
                exposed_ports[key] = {}
                if clean_net != "host":
                    binding: dict[str, str] = {"HostPort": host_port_str}
                    if host_ip:
                        binding["HostIp"] = host_ip
                    port_bindings.setdefault(key, []).append(binding)

        # Environment variables validation
        env_list: list[str] = []
        if env is not None:
            if not isinstance(env, list):
                raise SecurityBoundaryError("INVALID_FIELD_TYPE", "字段 env 必须为数组", int(HTTPStatus.BAD_REQUEST))
            if len(env) > 256:
                raise SecurityBoundaryError("INVALID_ENV_SPEC", "环境变量数量不能超过 256 项", int(HTTPStatus.BAD_REQUEST))
            for item in env:
                if isinstance(item, dict):
                    ekey = str(item.get("key") or "").strip()
                    eval_raw = item.get("value")
                    eval_str = "" if eval_raw is None else str(eval_raw)
                elif isinstance(item, str) and "=" in item:
                    ekey, eval_str = item.split("=", 1)
                    ekey = ekey.strip()
                else:
                    raise SecurityBoundaryError(
                        "INVALID_ENV_SPEC",
                        "环境变量项须为 {key, value} 对象或 KEY=VALUE 字符串",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                if not ekey or not self._ENV_KEY_RE.fullmatch(ekey):
                    raise SecurityBoundaryError(
                        "INVALID_ENV_SPEC",
                        f"环境变量名称非法: {ekey}",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                if "\x00" in eval_str:
                    raise SecurityBoundaryError(
                        "INVALID_ENV_SPEC",
                        f"环境变量 {ekey} 包含非法 NUL 字符",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                env_list.append(f"{ekey}={eval_str}")

        # Mounts validation (bind mounts + named volumes)
        engine_mounts: list[dict[str, Any]] = []
        seen_targets: set[str] = set()
        if mounts is not None:
            if not isinstance(mounts, list):
                raise SecurityBoundaryError("INVALID_FIELD_TYPE", "字段 mounts 必须为数组", int(HTTPStatus.BAD_REQUEST))
            if len(mounts) > 64:
                raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "挂载条目数量不能超过 64 项", int(HTTPStatus.BAD_REQUEST))
            for item in mounts:
                if not isinstance(item, dict):
                    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "挂载项必须为对象", int(HTTPStatus.BAD_REQUEST))
                m_type = str(item.get("type") or "bind").strip().lower()
                if m_type not in ("bind", "volume"):
                    raise SecurityBoundaryError(
                        "INVALID_VOLUME_SPEC",
                        "挂载类型仅支持 bind 或 volume",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                raw_source = item.get("source")
                raw_target = item.get("target")
                read_only = item.get("readOnly", False)
                if not isinstance(read_only, bool):
                    raise SecurityBoundaryError("INVALID_FIELD_TYPE", "挂载 readOnly 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
                if not isinstance(raw_target, str) or not raw_target.strip() or not raw_target.startswith("/") or any(
                    ord(c) < 32 or ord(c) == 127 for c in raw_target
                ):
                    raise SecurityBoundaryError(
                        "INVALID_VOLUME_SPEC",
                        "容器内挂载目标路径必须为合法 POSIX 绝对路径",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                norm_target = posixpath.normpath(raw_target.strip())
                if norm_target in seen_targets:
                    raise SecurityBoundaryError(
                        "INVALID_VOLUME_SPEC",
                        f"容器内挂载目标路径重复: {norm_target}",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                seen_targets.add(norm_target)

                if m_type == "volume":
                    vol_name = str(raw_source or "").strip()
                    if not vol_name or not NAMED_VOLUME_RE.fullmatch(vol_name):
                        raise SecurityBoundaryError(
                            "INVALID_VOLUME_SPEC",
                            f"命名卷名称格式非法: {vol_name}",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    engine_mounts.append(
                        {
                            "Type": "volume",
                            "Source": vol_name,
                            "Target": norm_target,
                            "ReadOnly": read_only,
                        }
                    )
                else:
                    if not isinstance(raw_source, str) or not raw_source.strip():
                        raise SecurityBoundaryError(
                            "INVALID_VOLUME_SPEC",
                            "宿主机绑定挂载必须提供有效的 source 路径",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    resolved_paths: set[str] = set()
                    # Permanent red-line check in ALL modes (/data/docker, /nas/pool0/*/bak)
                    norm_host = _assert_not_protected_host_path(
                        raw_source.strip(),
                        self.sandbox,
                        allow_host_privilege=host_priv_enabled,
                        resolved_paths=resolved_paths,
                    )
                    try:
                        _norm_logical, host_resolved = self.sandbox.normalize_logical_and_host_path(raw_source.strip())
                        bind_source = host_resolved.as_posix()
                    except SecurityBoundaryError as exc:
                        if not host_priv_enabled:
                            raise SecurityBoundaryError(
                                "SYSTEM_MOUNT_DENIED",
                                f"普通模式下禁止挂载数据池目录之外的宿主机路径: {exc.message}",
                                int(HTTPStatus.FORBIDDEN),
                            ) from exc
                        bind_source = norm_host
                        note = next(
                            (n for p in sorted(resolved_paths | {norm_host}) if (n := _protected_parent_exposure_note(p))),
                            "",
                        )
                        collector.add(
                            "host_bind_mounts",
                            f"{clean_name}: {norm_host} -> {norm_target}{':ro' if read_only else ''}{note}",
                            high_risk=any(
                                _is_high_risk_host_mount(path, owner_id=self.sandbox.owner_id)
                                for path in resolved_paths | {norm_host}
                            ),
                        )
                    engine_mounts.append(
                        {
                            "Type": "bind",
                            "Source": bind_source,
                            "Target": norm_target,
                            "ReadOnly": read_only,
                            "BindOptions": {"CreateMountpoint": False},
                        }
                    )

        findings = collector.to_list()
        if findings:
            if not confirm_host_privilege:
                raise HostPrivilegeConfirmationRequired(
                    f"容器 {clean_name} 包含宿主级高权限配置，请核对风险列表并确认后继续",
                    findings=findings,
                    action_kind=action_kind,
                    extra={"containerName": clean_name},
                )
            if not self.host_privilege.is_enabled():
                raise SecurityBoundaryError(
                    "HOST_PRIVILEGE_REQUIRED",
                    "执行前宿主级权限模式已撤销或未启用，已中止操作",
                    int(HTTPStatus.FORBIDDEN),
                )

        create_body: dict[str, Any] = copy.deepcopy(base_body) if isinstance(base_body, dict) else {}
        create_body["Image"] = clean_image
        if env is not None:
            if env_list:
                create_body["Env"] = env_list
            else:
                create_body.pop("Env", None)
        if ports is not None:
            if exposed_ports and clean_net != "host":
                create_body["ExposedPorts"] = exposed_ports
            else:
                create_body.pop("ExposedPorts", None)

        host_cfg = create_body.get("HostConfig")
        if not isinstance(host_cfg, dict):
            host_cfg = {}
            create_body["HostConfig"] = host_cfg
        host_cfg["RestartPolicy"] = {"Name": clean_policy, "MaximumRetryCount": 0}
        host_cfg["NetworkMode"] = clean_net
        host_cfg["Privileged"] = privileged
        if ports is not None:
            if port_bindings and clean_net != "host":
                host_cfg["PortBindings"] = port_bindings
            else:
                host_cfg.pop("PortBindings", None)
        if mounts is not None:
            host_cfg.pop("Binds", None)
            if engine_mounts:
                host_cfg["Mounts"] = engine_mounts
            else:
                host_cfg.pop("Mounts", None)
        if devices is not None:
            if engine_devices:
                host_cfg["Devices"] = engine_devices
            else:
                host_cfg.pop("Devices", None)
        if norm_cpu is not None:
            host_cfg["NanoCpus"] = int(round(norm_cpu * 1_000_000_000)) if norm_cpu > 0 else 0
        if norm_mem is not None:
            host_cfg["Memory"] = norm_mem
            host_cfg["MemorySwap"] = norm_mem if norm_mem > 0 else 0

        # Keep NetworkingConfig aligned when network mode changed
        if clean_net in ("host", "none"):
            create_body.pop("NetworkingConfig", None)
        elif clean_net not in ("bridge", "default"):
            create_body["NetworkingConfig"] = {"EndpointsConfig": {clean_net: {}}}

        return clean_name, create_body, bool(findings)

    def create_standalone_container(
        self,
        *,
        name: str,
        image: str,
        ports: Any = None,
        mounts: Any = None,
        env: Any = None,
        network: str = "bridge",
        restart_policy: str = "unless-stopped",
        cpu_limit_cores: float | int | None = None,
        memory_limit_bytes: int | float | None = None,
        start: bool = True,
        privileged: bool = False,
        devices: Any = None,
        confirm_host_privilege: bool = False,
    ) -> dict[str, Any]:
        clean_name, create_body, used_host_priv = self._validate_and_build_standalone_spec(
            name=name,
            image=image,
            ports=ports,
            mounts=mounts,
            env=env,
            network=network,
            restart_policy=restart_policy,
            cpu_limit_cores=cpu_limit_cores,
            memory_limit_bytes=memory_limit_bytes,
            privileged=privileged,
            devices=devices,
            confirm_host_privilege=confirm_host_privilege,
            action_kind="container_create",
        )
        engine = self._get_engine_client()
        try:
            new_cid = engine.create_container(clean_name, create_body)
        except DockerEngineApiError as exc:
            raise classify_engine_api_error(exc, "CONTAINER_CREATE_FAILED") from exc

        if start:
            try:
                engine.start_container(new_cid)
            except DockerEngineApiError as exc:
                try:
                    engine.remove_container(new_cid, force=True)
                except (DockerEngineApiError, SecurityBoundaryError):
                    pass
                raise classify_engine_api_error(exc, "CONTAINER_START_FAILED") from exc

        try:
            _dk_log(
                logging.INFO,
                "standalone_container_created",
                name=clean_name,
                image=create_body["Image"],
                started=bool(start),
                host_privilege=used_host_priv,
                persist=True,
            )
            return {
                "ok": True,
                "containerId": new_cid[:12] if len(new_cid) > 12 else new_cid,
                "fullContainerId": new_cid,
                "name": clean_name,
                "image": create_body["Image"],
                "started": bool(start),
                "containers": self.list_containers(),
            }
        finally:
            self.invalidate_overview_cache()

    def _assert_standalone_container_scope(
        self,
        old_inspect: dict[str, Any],
        cleaned_ref: str,
        *,
        action_label: str = "编辑重建",
    ) -> tuple[str, str]:
        container_name = str(old_inspect.get("Name") or "").strip().lstrip("/") or cleaned_ref
        old_cid = str(old_inspect.get("Id") or "").strip()
        old_cfg = old_inspect.get("Config") or {}
        labels = old_cfg.get("Labels") if isinstance(old_cfg.get("Labels"), dict) else {}

        if is_protected_container_name(container_name) or is_protected_container_name(cleaned_ref):
            raise SecurityBoundaryError(
                "PROTECTED_CONTAINER",
                f"系统核心守护容器 miot_central 受保护，禁止{action_label}",
                int(HTTPStatus.FORBIDDEN),
            )
        managed_hub = (
            str(labels.get(MANAGED_CONTAINER_LABEL_KEY) or "").strip().lower() == "true"
            or str(labels.get("io.xiaomi.pluginhub.managed") or "").strip().lower() == "true"
        )
        if managed_hub:
            raise SecurityBoundaryError(
                "MANAGED_PLUGIN_CONTAINER",
                f"容器 {container_name} 由插件托管，请前往对应插件工作台管理",
                int(HTTPStatus.FORBIDDEN),
            )
        if BACKUP_NAME_MARKER in container_name:
            raise SecurityBoundaryError(
                "UPGRADE_BACKUP_CONTAINER",
                f"容器 {container_name} 为升级备份残留容器，请通过顶部「未完成升级恢复」横幅处理",
                int(HTTPStatus.CONFLICT),
            )
        compose_project = str(labels.get("com.docker.compose.project") or "").strip()
        if compose_project:
            raise SecurityBoundaryError(
                "COMPOSE_CONTAINER_UNSUPPORTED",
                f"容器 {container_name} 属于 Compose 编排栈「{compose_project}」，请在「Compose 编排」页管理",
                int(HTTPStatus.CONFLICT),
            )
        return container_name, old_cid

    @staticmethod
    def _extract_exportable_container_config(
        inspect_data: dict[str, Any],
        image_inspect: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Extract a sanitized, exportable single-container config free of ephemeral runtime IDs."""
        cfg = inspect_data.get("Config") if isinstance(inspect_data.get("Config"), dict) else {}
        hc = inspect_data.get("HostConfig") if isinstance(inspect_data.get("HostConfig"), dict) else {}
        img_cfg = image_inspect.get("Config") if isinstance(image_inspect, dict) and isinstance(image_inspect.get("Config"), dict) else None

        name = str(inspect_data.get("Name") or "").strip().lstrip("/")
        image = str(cfg.get("Image") or "").strip()
        raw_policy = str((hc.get("RestartPolicy") or {}).get("Name") or "no").strip()
        restart_policy = raw_policy if raw_policy in VALID_RESTART_POLICIES else "no"
        raw_net = str(hc.get("NetworkMode") or "bridge").strip() or "bridge"
        network = "bridge" if raw_net == "default" else raw_net

        # Ports
        ports: list[dict[str, Any]] = []
        raw_bindings = hc.get("PortBindings")
        if isinstance(raw_bindings, dict):
            for key, entries in sorted(raw_bindings.items()):
                parts = str(key).split("/", 1)
                try:
                    cport = int(parts[0])
                except ValueError:
                    continue
                proto = parts[1].lower() if len(parts) > 1 and parts[1].lower() in ("tcp", "udp") else "tcp"
                if isinstance(entries, list) and entries:
                    for b in entries:
                        if not isinstance(b, dict):
                            continue
                        hport_raw = str(b.get("HostPort") or "").strip()
                        hport: int | None = None
                        if hport_raw:
                            try:
                                hport = int(hport_raw)
                            except ValueError:
                                hport = None
                        hip = str(b.get("HostIp") or "").strip()
                        entry: dict[str, Any] = {"containerPort": cport, "protocol": proto}
                        if hport is not None:
                            entry["hostPort"] = hport
                        if hip and hip not in ("0.0.0.0", "::"):
                            entry["hostIp"] = hip
                        ports.append(entry)
                else:
                    ports.append({"containerPort": cport, "protocol": proto})

        # Mounts (normalized bind & named volumes; exclude anonymous ephemeral IDs)
        mounts: list[dict[str, Any]] = []
        seen_targets: set[str] = set()
        raw_hc_mounts = hc.get("Mounts")
        if isinstance(raw_hc_mounts, list):
            for m in raw_hc_mounts:
                if not isinstance(m, dict):
                    continue
                m_type = str(m.get("Type") or "").strip().lower()
                src = str(m.get("Source") or "").strip()
                tgt = str(m.get("Target") or "").strip()
                if m_type not in ("bind", "volume") or not src or not tgt or tgt in seen_targets:
                    continue
                seen_targets.add(tgt)
                mounts.append(
                    {"type": m_type, "source": src, "target": tgt, "readOnly": bool(m.get("ReadOnly"))}
                )
        raw_binds = hc.get("Binds")
        if isinstance(raw_binds, list):
            for raw_bind in raw_binds:
                if not isinstance(raw_bind, str):
                    continue
                b_parts = raw_bind.split(":")
                if len(b_parts) < 2:
                    continue
                src, tgt = b_parts[0].strip(), b_parts[1].strip()
                if not src or not tgt or tgt in seen_targets:
                    continue
                opts = [tok.strip().lower() for tok in ":".join(b_parts[2:]).split(",") if tok.strip()] if len(b_parts) >= 3 else []
                m_type = "bind" if src.startswith("/") else "volume"
                seen_targets.add(tgt)
                mounts.append({"type": m_type, "source": src, "target": tgt, "readOnly": "ro" in opts})

        # Env (filter out unchanged image defaults when image inspect is available)
        env_out: list[dict[str, str]] = []
        img_env_set = set(str(e) for e in (img_cfg.get("Env") or []) if isinstance(e, str)) if img_cfg else set()
        for raw_e in (cfg.get("Env") or []):
            if not isinstance(raw_e, str) or "=" not in raw_e:
                continue
            if img_env_set and raw_e in img_env_set:
                continue
            ek, ev = raw_e.split("=", 1)
            if ek:
                env_out.append({"key": ek, "value": ev})

        raw_nano = hc.get("NanoCpus")
        cpu_cores = (
            round(float(raw_nano) / 1_000_000_000.0, 4)
            if isinstance(raw_nano, (int, float)) and not isinstance(raw_nano, bool) and raw_nano > 0
            else 0
        )
        raw_mem = hc.get("Memory")
        mem_bytes = (
            int(raw_mem)
            if isinstance(raw_mem, (int, float)) and not isinstance(raw_mem, bool) and raw_mem > 0
            else 0
        )

        devices_out: list[str] = []
        for dev in (hc.get("Devices") or []):
            if isinstance(dev, dict):
                hp = str(dev.get("PathOnHost") or "").strip()
                cp = str(dev.get("PathInContainer") or "").strip()
                perms = str(dev.get("CgroupPermissions") or "rwm").strip() or "rwm"
                if hp and cp:
                    devices_out.append(f"{hp}:{cp}:{perms}")

        return {
            "schemaVersion": 1,
            "kind": "dockerctl.container-config",
            "name": name,
            "image": image,
            "restartPolicy": restart_policy,
            "network": network,
            "ports": ports,
            "mounts": mounts,
            "env": env_out,
            "cpuLimitCores": cpu_cores,
            "memoryLimitBytes": mem_bytes,
            "privileged": bool(hc.get("Privileged")),
            "devices": devices_out,
        }

    def get_container_config(self, *, container_id: str) -> dict[str, Any]:
        cleaned_ref = self._validate_container_ref(container_id)
        engine = self._get_engine_client()
        try:
            inspect_data = engine.inspect_container(cleaned_ref)
        except DockerEngineApiError as exc:
            raise classify_engine_api_error(exc, "CONTAINER_INSPECT_FAILED") from exc

        container_name, old_cid = self._assert_standalone_container_scope(
            inspect_data,
            cleaned_ref,
            action_label="导出或编辑配置",
        )
        img_id = str(inspect_data.get("Image") or "").strip()
        img_inspect: dict[str, Any] | None = None
        if img_id:
            try:
                img_inspect = engine.inspect_image(img_id)
            except (DockerEngineApiError, SecurityBoundaryError):
                img_inspect = None

        config = self._extract_exportable_container_config(inspect_data, img_inspect)
        return {
            "ok": True,
            "containerId": old_cid[:12] if len(old_cid) > 12 else old_cid,
            "containerName": container_name,
            "config": config,
        }

    def recreate_standalone_container(
        self,
        *,
        container_id: str,
        name: str = "",
        image: str = "",
        ports: Any = None,
        mounts: Any = None,
        env: Any = None,
        network: str = "",
        restart_policy: str = "",
        cpu_limit_cores: float | int | None = None,
        memory_limit_bytes: int | float | None = None,
        privileged: bool = False,
        devices: Any = None,
        confirm_host_privilege: bool = False,
    ) -> dict[str, Any]:
        cleaned_ref = self._validate_container_ref(container_id)
        engine = self._get_engine_client()
        try:
            old_inspect = engine.inspect_container(cleaned_ref)
        except DockerEngineApiError as exc:
            raise classify_engine_api_error(exc, "CONTAINER_INSPECT_FAILED") from exc

        old_name, old_cid = self._assert_standalone_container_scope(
            old_inspect,
            cleaned_ref,
            action_label="单容器编辑重建",
        )
        if (old_inspect.get("HostConfig") or {}).get("AutoRemove") is True:
            raise SecurityBoundaryError(
                "AUTO_REMOVE_CONTAINER_UNSUPPORTED",
                "自动删除容器无法保留旧实例进行安全编辑回滚",
                int(HTTPStatus.CONFLICT),
            )
        if any(
            str(tx.get("containerName") or "") == old_name or str(tx.get("originalContainerId") or "") == old_cid
            for tx in self._load_all_container_upgrade_txs()
        ):
            raise SecurityBoundaryError(
                "UPGRADE_PENDING_RECOVERY",
                f"容器 {old_name} 存在未完成的升级事务记录，请先在顶部恢复横幅中选择回滚或确认完成",
                int(HTTPStatus.CONFLICT),
            )

        old_cfg = old_inspect.get("Config") or {}
        old_hc = old_inspect.get("HostConfig") or {}
        old_image_id = str(old_inspect.get("Image") or "").strip()
        old_img_inspect: dict[str, Any] | None = None
        if old_image_id:
            try:
                old_img_inspect = engine.inspect_image(old_image_id)
            except (DockerEngineApiError, SecurityBoundaryError):
                old_img_inspect = None

        target_name_raw = (name or "").strip() or old_name
        target_image_raw = (image or "").strip() or str(old_cfg.get("Image") or "").strip()
        target_network = (network or "").strip() or str(old_hc.get("NetworkMode") or "bridge").strip() or "bridge"
        target_policy = (
            (restart_policy or "").strip()
            or str((old_hc.get("RestartPolicy") or {}).get("Name") or "no").strip()
            or "no"
        )

        base_body, extra_networks = build_recreate_spec(old_inspect, old_img_inspect, target_image_raw)
        clean_name, create_body, _used_host_priv = self._validate_and_build_standalone_spec(
            name=target_name_raw,
            image=target_image_raw,
            ports=ports,
            mounts=mounts,
            env=env,
            network=target_network,
            restart_policy=target_policy,
            cpu_limit_cores=cpu_limit_cores,
            memory_limit_bytes=memory_limit_bytes,
            privileged=privileged,
            devices=devices,
            confirm_host_privilege=confirm_host_privilege,
            action_kind="container_recreate",
            base_body=base_body,
        )

        old_state = old_inspect.get("State")
        was_running = _matches_upgrade_state(old_state, running=True)
        if not was_running and not _matches_upgrade_state(old_state, running=False):
            raise SecurityBoundaryError(
                "CONTAINER_STATE_CONFLICT",
                "原容器不处于正常运行或停止状态，未执行编辑重建",
                int(HTTPStatus.CONFLICT),
            )

        backup_name = f"{old_name}{BACKUP_NAME_MARKER}{(old_cid[:6] or secrets.token_hex(3))}"
        stopped_old = False
        renamed_old = False
        new_cid = ""

        try:
            if was_running:
                engine.stop_container(old_cid, timeout_sec=15)
                stopped_old = True
            engine.rename_container(old_cid, backup_name)
            renamed_old = True

            new_cid = engine.create_container(clean_name, create_body)
            old_primary_net = str(old_hc.get("NetworkMode") or "bridge").strip() or "bridge"
            if target_network == old_primary_net and target_network not in ("host", "none"):
                for net_name, ep_cfg in extra_networks:
                    engine.connect_network(net_name, new_cid, ep_cfg)

            if was_running:
                engine.start_container(new_cid)
                new_inspect = engine.inspect_container(new_cid)
                has_hc, wait_budget = compute_healthcheck_timeout_sec(new_inspect)
                if not has_hc:
                    wait_budget = self._no_healthcheck_stability_sec
                wait_start = self.monotonic_clock()
                while True:
                    cur_inspect = engine.inspect_container(new_cid)
                    cur_state = cur_inspect.get("State") or {}
                    is_oom = bool(cur_state.get("OOMKilled"))
                    restart_count = int(cur_inspect.get("RestartCount") or cur_state.get("RestartCount") or 0)
                    exit_code = int(cur_state.get("ExitCode") or 0)
                    if is_oom or restart_count > 0 or not _matches_upgrade_state(cur_state, running=True):
                        detail = (
                            "重建容器触发 OOM 内存溢出被终止"
                            if is_oom
                            else f"重建容器不再正常运行（status={cur_state.get('Status')}, exitCode={exit_code}, restartCount={restart_count}）"
                        )
                        raise SecurityBoundaryError("NEW_CONTAINER_UNHEALTHY", detail, int(HTTPStatus.BAD_GATEWAY))
                    elapsed = max(0.0, self.monotonic_clock() - wait_start)
                    if has_hc:
                        health_status = str((cur_state.get("Health") or {}).get("Status") or "").strip().lower()
                        if health_status == "healthy":
                            break
                        if health_status == "unhealthy":
                            raise SecurityBoundaryError(
                                "NEW_CONTAINER_UNHEALTHY",
                                "重建容器 HEALTHCHECK 状态报告为 unhealthy",
                                int(HTTPStatus.BAD_GATEWAY),
                            )
                        if elapsed >= wait_budget:
                            raise SecurityBoundaryError(
                                "NEW_CONTAINER_HEALTH_TIMEOUT",
                                f"等待重建容器 HEALTHCHECK 健康就绪超时（{int(wait_budget)} 秒内仍为 {health_status or 'starting'}）",
                                int(HTTPStatus.GATEWAY_TIMEOUT),
                            )
                    else:
                        if elapsed >= wait_budget:
                            break
                    sleep_slice = min(self._upgrade_poll_interval_sec, max(0.001, wait_budget - elapsed))
                    self._sleep_fn(sleep_slice)
                health_mode = "healthcheck" if has_hc else "running_stability_15s"
                health_summary = (
                    f"容器 {clean_name} 编辑重建并通过 HEALTHCHECK 健康核验，旧备份容器已清理。"
                    if has_hc
                    else f"容器 {clean_name} 编辑重建完成：已通过运行稳定性核验，旧备份容器已清理。"
                )
            else:
                health_mode = "stopped_recreated"
                health_summary = f"容器 {clean_name} 编辑前处于停止状态，已按新配置重建并保持停止。"
        except Exception as mut_exc:
            mutated = stopped_old or renamed_old or bool(new_cid)
            if not mutated:
                if isinstance(mut_exc, DockerEngineApiError):
                    raise classify_engine_api_error(mut_exc, "CONTAINER_RECREATE_FAILED") from mut_exc
                raise
            reason_text = (
                mut_exc.message
                if isinstance(mut_exc, (SecurityBoundaryError, DockerEngineApiError))
                else str(mut_exc) or type(mut_exc).__name__
            )
            # Roll back cleanly with v=0 so user volumes remain intact.
            if new_cid:
                try:
                    engine.remove_container(new_cid, force=True)
                except (DockerEngineApiError, SecurityBoundaryError):
                    pass
            if renamed_old:
                try:
                    engine.rename_container(old_cid, old_name)
                except (DockerEngineApiError, SecurityBoundaryError):
                    pass
            if was_running and stopped_old:
                try:
                    engine.start_container(old_cid)
                except (DockerEngineApiError, SecurityBoundaryError):
                    pass
            self.invalidate_overview_cache()
            _dk_log(
                logging.WARNING,
                "standalone_container_recreate_rolled_back",
                container=old_name,
                reason=reason_text,
                persist=True,
            )
            raise SecurityBoundaryError(
                "CONTAINER_RECREATE_ROLLED_BACK",
                f"容器 {old_name} 编辑重建失败（{reason_text}），已使用 v=0 清理失败实例并自动回滚至原容器（{UPGRADE_VOLUME_NON_ROLLBACK_WARNING}）",
                int(HTTPStatus.BAD_GATEWAY),
            ) from mut_exc

        # Remove backup container with v=0
        try:
            engine.remove_container(old_cid, force=True)
        except DockerEngineApiError:
            pass

        try:
            _dk_log(
                logging.INFO,
                "standalone_container_recreated",
                old_name=old_name,
                new_name=clean_name,
                old_id=old_cid[:12],
                new_id=new_cid[:12],
                persist=True,
            )
            return {
                "ok": True,
                "containerName": clean_name,
                "oldContainerId": old_cid[:12] if len(old_cid) > 12 else old_cid,
                "newContainerId": new_cid[:12] if len(new_cid) > 12 else new_cid,
                "recreated": True,
                "healthVerificationMode": health_mode,
                "healthVerificationSummary": health_summary,
                "containers": self.list_containers(),
            }
        finally:
            self.invalidate_overview_cache()

    _LOG_SINCE_UNIX_RE = re.compile(r"^\d{1,12}(?:\.\d{1,9})?$")
    _LOG_SINCE_ISO_RE = re.compile(
        r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})?$"
    )
    _LOG_SINCE_DURATION_RE = re.compile(r"^(?:\d+(?:ms|s|m|h))+$")

    @classmethod
    def _validate_log_since(cls, since: str | None) -> str | None:
        if since is None:
            return None
        cleaned = str(since).strip()
        if not cleaned:
            return None
        if cleaned.startswith("-") or len(cleaned) > 64:
            raise SecurityBoundaryError(
                "INVALID_SINCE",
                "since 参数格式无效，不允许以短横线开头或超过长度限制",
                int(HTTPStatus.BAD_REQUEST),
            )
        if cls._LOG_SINCE_UNIX_RE.match(cleaned) or cls._LOG_SINCE_DURATION_RE.match(cleaned):
            return cleaned
        if cls._LOG_SINCE_ISO_RE.match(cleaned):
            try:
                # Truncate fractional seconds to 6 digits for Python <3.11 compatibility if needed
                iso_candidate = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
                iso_candidate = re.sub(r"(\.\d{6})\d+", r"\1", iso_candidate)
                datetime.datetime.fromisoformat(iso_candidate)
            except ValueError as exc:
                raise SecurityBoundaryError(
                    "INVALID_SINCE",
                    "since 参数不是有效的时间值",
                    int(HTTPStatus.BAD_REQUEST),
                ) from exc
            return cleaned
        raise SecurityBoundaryError(
            "INVALID_SINCE",
            "since 参数仅支持 RFC3339 时间、Unix 时间戳或相对时长（如 10m）",
            int(HTTPStatus.BAD_REQUEST),
        )

    def get_container_logs(
        self,
        *,
        container_id: str,
        tail: int = 200,
        timestamps: bool = False,
        since: str | None = None,
    ) -> dict[str, Any]:
        target = self._validate_container_ref(container_id)
        bounded_tail = max(1, min(500, int(tail)))
        cleaned_since = self._validate_log_since(since)
        cmd = [self.docker_bin, "logs", "--tail", str(bounded_tail)]
        if timestamps:
            cmd.append("--timestamps")
        if cleaned_since is not None:
            cmd.extend(["--since", cleaned_since])
        cmd.append(target)
        fetched_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rc, out, err = self.cmd_runner(cmd, 10.0)
        if rc != 0:
            raise classify_docker_cli_error(err)
        combined = (out + ("\n" + err if err else "")).strip()
        truncated = len(combined) > 65536
        return {
            "ok": True,
            "containerId": target,
            "logs": combined[-65536:],
            "truncated": truncated,
            "fetchedAt": fetched_at,
        }

    def _pull_docker_image_with_progress(
        self,
        cleaned_ref: str,
        op_id: str | None,
    ) -> str:
        parser = DockerPullProgressParser()
        last_emit = [0.0]

        def _on_pull_chunk(stream_name: str, chunk: str) -> None:
            snap = parser.feed_text(chunk, stream=stream_name)
            if snap is None:
                return
            now_mono = self.monotonic_clock()
            if now_mono - last_emit[0] < 0.2:
                return
            last_emit[0] = now_mono
            self._update_operation_progress(
                op_id,
                stage=snap["stage"],
                progress_mode=snap["progressMode"],
                percent=snap["percent"],
                detail=snap["detail"],
            )

        self._update_operation_progress(
            op_id,
            stage="连接镜像仓库并拉取镜像层",
            progress_mode="indeterminate",
            detail=f"目标镜像：{cleaned_ref}",
        )
        if self.cmd_runner is _default_cmd_runner:
            rc, out, err = run_streaming_command(
                [self.docker_bin, "pull", cleaned_ref],
                180.0,
                env=_sanitized_docker_subprocess_env(),
                on_output_chunk=_on_pull_chunk,
                missing_bin_code="DAEMON_UNAVAILABLE",
                missing_bin_message="未找到宿主机 Docker 客户端二进制或守护进程尚未就绪",
                timeout_code="PULL_TIMEOUT",
                timeout_message="容器引擎或远端镜像仓库响应超时，请检查网络连接后重试",
            )
        else:
            rc, out, err = self.cmd_runner([self.docker_bin, "pull", cleaned_ref], 180.0)
            if out:
                parser.feed_text(out, stream="stdout")
            if err:
                parser.feed_text(err, stream="stderr")
        final_snap = parser.flush() or parser.snapshot()
        if final_snap["progressMode"] == "determinate":
            self._update_operation_progress(
                op_id,
                stage=final_snap["stage"],
                progress_mode=final_snap["progressMode"],
                percent=final_snap["percent"],
                detail=final_snap["detail"],
            )
        if rc != 0:
            raise classify_docker_cli_error(err or out, "PULL_FAILED")
        now_ms = int(self.wall_clock() * 1000)
        norm_ref = _normalize_image_ref_key(cleaned_ref)
        with self._lock:
            self._pulled_at_map[norm_ref] = now_ms
            self._save_image_meta_locked()
        return norm_ref

    def pull_image(
        self,
        *,
        image_ref: str,
        _operation_id: str | None = None,
        _semaphore_held: bool = False,
    ) -> dict[str, Any]:
        cleaned_ref = (image_ref or "").strip()
        if not IMAGE_REF_RE.fullmatch(cleaned_ref) or cleaned_ref.startswith("-"):
            raise SecurityBoundaryError("INVALID_IMAGE_REF", "镜像名称或标签格式非法", int(HTTPStatus.BAD_REQUEST))
        if not _semaphore_held and not self._pull_semaphore.acquire(timeout=0.01):
            active_view = self._find_active_operation(kinds=("pull_image", "compose_up", "container_upgrade"))
            raise OperationConflictError(
                "PULL_IN_PROGRESS",
                "当前已有镜像拉取、容器升级或编排部署任务正在占用网络与存储带宽，请等待其完成后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        op_id = _operation_id
        owns_op = False
        try:
            if op_id is None:
                op_id, _ = self._create_operation(kind="pull_image", target=cleaned_ref)
                owns_op = True
            try:
                norm_ref = self._pull_docker_image_with_progress(cleaned_ref, op_id)
                self._update_operation_progress(
                    op_id,
                    stage="更新本地镜像索引",
                    progress_mode="determinate",
                    percent=100.0,
                    detail=f"镜像 {norm_ref} 拉取完成",
                )
                res = {
                    "ok": True,
                    "pulledImage": norm_ref,
                    "images": self.list_images("pulled_desc"),
                    "operationId": op_id,
                    "operationStatus": "succeeded",
                }
                if owns_op:
                    self._finish_operation_success(op_id, res)
                _dk_log(logging.INFO, "image_pull_ok", image=norm_ref)
                return res
            except Exception as exc:
                _dk_log(
                    logging.ERROR,
                    "image_pull_failed",
                    image=cleaned_ref,
                    error_code=getattr(exc, "code", None),
                    exc_type=type(exc).__name__,
                )
                if owns_op and op_id is not None:
                    self._finish_operation_error(op_id, exc)
                raise
        finally:
            if not _semaphore_held:
                self._pull_semaphore.release()

    def start_pull_image_operation(
        self,
        *,
        image_ref: str,
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        cleaned_ref = (image_ref or "").strip()
        if not IMAGE_REF_RE.fullmatch(cleaned_ref) or cleaned_ref.startswith("-"):
            raise SecurityBoundaryError("INVALID_IMAGE_REF", "镜像名称或标签格式非法", int(HTTPStatus.BAD_REQUEST))
        if not self._pull_semaphore.acquire(timeout=0.01):
            active_view = self._find_active_operation(kinds=("pull_image", "compose_up", "container_upgrade"))
            raise OperationConflictError(
                "PULL_IN_PROGRESS",
                "当前已有镜像拉取、容器升级或编排部署任务正在占用网络与存储带宽，请等待其完成后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        return self._run_tracked_operation(
            kind="pull_image",
            target=cleaned_ref,
            wait_timeout_sec=wait_timeout_sec,
            release_slot=self._pull_semaphore.release,
            runner_fn=lambda op_id: self.pull_image(
                image_ref=cleaned_ref,
                _operation_id=op_id,
                _semaphore_held=True,
            ),
        )

    def remove_image(self, *, image_ref: str) -> dict[str, Any]:
        cleaned_ref = (image_ref or "").strip()
        if not IMAGE_REF_RE.fullmatch(cleaned_ref) or cleaned_ref.startswith("-"):
            raise SecurityBoundaryError("INVALID_IMAGE_REF", "镜像标识格式非法", int(HTTPStatus.BAD_REQUEST))
        try:
            rc, _, err = self.cmd_runner([self.docker_bin, "rmi", cleaned_ref], 30.0)
            if rc != 0:
                if "conflict" in err.lower() and ("container" in err.lower() or "in use" in err.lower()):
                    raise SecurityBoundaryError("IMAGE_IN_USE", "镜像被容器占用，请先处理相关容器", 409)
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
        finally:
            self.invalidate_overview_cache()

    def _volume_cfg_declares_host_privilege(self, v_cfg: dict[str, Any]) -> bool:
        drv = str(v_cfg.get("driver") or "").strip().lower()
        if drv and drv != "local":
            return True
        drv_opts = v_cfg.get("driver_opts")
        if not isinstance(drv_opts, dict) or not drv_opts:
            return False
        if set(drv_opts.keys()) - {"type", "o", "device"}:
            return True
        opt_type = drv_opts.get("type")
        if opt_type is not None and (not isinstance(opt_type, str) or opt_type.strip().lower() != "none"):
            return True
        opt_o = drv_opts.get("o")
        if opt_o is not None:
            if not isinstance(opt_o, str) or not opt_o.strip():
                return True
            toks = [tok.strip().lower() for tok in opt_o.split(",") if tok.strip()]
            if not toks or "bind" not in toks or any(tok not in ("bind", "ro", "rw") for tok in toks):
                return True
        raw_dev = drv_opts.get("device")
        if not isinstance(raw_dev, str) or not raw_dev.strip():
            return True
        try:
            # The auditor already rewrote an ordinary device to its physical data-pool path.
            device = Path(_unescape_compose_dollars(raw_dev))
            relative = device.relative_to(self.sandbox.data_root)
            self.sandbox.normalize_logical_and_host_path(
                (Path(self.sandbox.default_logical_root) / relative).as_posix()
            )
        except (ValueError, SecurityBoundaryError):
            return True
        return False

    def _verify_compose_volume_ownership(
        self,
        stack_name: str,
        safe_doc: dict[str, Any],
        *,
        allow_host_privilege: bool = False,
    ) -> None:
        top_vols = safe_doc.get("volumes")
        if not isinstance(top_vols, dict) or not top_vols:
            return
        for _alias, v_cfg in top_vols.items():
            if not isinstance(v_cfg, dict):
                continue
            is_external = bool(v_cfg.get("external"))
            expected_managed_name = f"xmhub_{stack_name}_{_alias}"
            vol_name = str(v_cfg.get("name") or (_alias if is_external else "")).strip()
            if not vol_name:
                continue
            is_external_or_custom = is_external or (vol_name != expected_managed_name)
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
            opts = vol_info.get("Options") if isinstance(vol_info.get("Options"), dict) else {}
            if allow_host_privilege and is_external_or_custom:
                if opts and isinstance(opts.get("device"), str) and opts["device"].strip():
                    _assert_not_protected_host_path(
                        opts["device"],
                        self.sandbox,
                        allow_host_privilege=True,
                    )
                continue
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
            if allow_host_privilege and self._volume_cfg_declares_host_privilege(v_cfg):
                if opts and isinstance(opts.get("device"), str) and opts["device"].strip():
                    _assert_not_protected_host_path(
                        opts["device"],
                        self.sandbox,
                        allow_host_privilege=True,
                    )
                continue
            if vol_info.get("Driver", "local") != "local" or set(opts) - {"type", "o", "device"}:
                raise SecurityBoundaryError(
                    "SYSTEM_MOUNT_DENIED",
                    f"已有命名卷 {vol_name} 的驱动或挂载选项超出普通模式范围",
                )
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
                    _assert_not_protected_host_path(
                        dev_str,
                        self.sandbox,
                        allow_host_privilege=False,
                    )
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

    @staticmethod
    def _validate_stack_name(stack_name: str) -> str:
        cleaned_stack = (stack_name or "").strip().lower()
        if not STACK_NAME_RE.fullmatch(cleaned_stack):
            raise SecurityBoundaryError(
                "INVALID_STACK_NAME",
                "Compose 编排栈名称仅允许小写字母、数字、连字符和下划线（2~64 字符）",
                int(HTTPStatus.BAD_REQUEST),
            )
        return cleaned_stack

    def _load_existing_stack_env(self, stack_name: str) -> dict[str, str]:
        stack_path = self.compose_dir / stack_name
        if not stack_path.is_dir() or stack_path.is_symlink():
            return {}
        return read_compose_env_file(stack_path / ".env")

    def _require_compose_engine(self) -> tuple[dict[str, Any], list[str], bool]:
        self._invalidate_compose_probe_cache()
        engine_payload, compose_cmd_prefix, native_probe_err = self._probe_compose_engine()
        if compose_cmd_prefix is None:
            if engine_payload.get("managedInstalled") and not engine_payload.get("managedTrusted", True):
                raise SecurityBoundaryError(
                    "COMPOSE_ENGINE_UNTRUSTED",
                    str(
                        engine_payload.get("managedUntrustedReason")
                        or "当前受管 Compose 二进制未通过可信摘要校验，已禁止执行编排操作"
                    ),
                    int(HTTPStatus.FORBIDDEN),
                )
            classified = classify_docker_cli_error(native_probe_err, "__UNCLASSIFIED__")
            if classified.code != "__UNCLASSIFIED__":
                raise classified
            raise SecurityBoundaryError(
                "COMPOSE_ENGINE_MISSING",
                "当前设备未检测到可用的 Docker Compose 引擎，请先在「Compose 编排」页安装受管 Compose 引擎后再操作。",
                int(HTTPStatus.CONFLICT),
            )
        return engine_payload, compose_cmd_prefix, engine_payload["source"] == "managed_binary"

    @staticmethod
    def _build_compose_confirm_error(
        *,
        stack_name: str,
        findings: list[dict[str, Any]],
        action_kind: str = "compose_up",
    ) -> HostPrivilegeConfirmationRequired:
        return HostPrivilegeConfirmationRequired(
            f"Compose 编排栈 {stack_name} 使用了超出普通模式边界的宿主级能力，请核对风险清单并明确确认后再继续",
            findings=findings,
            warning=HOST_PRIVILEGE_BOUNDARY_WARNING,
            action_kind=action_kind,
            extra={"stackName": stack_name},
        )

    def _audit_compose_for_deploy(
        self,
        *,
        stack_name: str,
        yaml_text: str,
        confirm_host_privilege: bool,
        env_vars: dict[str, str] | None = None,
        action_kind: str = "compose_up",
    ) -> tuple[str, list[str], list[dict[str, Any]], bool]:
        allow_priv = self.is_host_privilege_enabled()
        pending_host_dirs: list[str] = []
        findings: list[dict[str, Any]] = []
        resolved_env = {} if env_vars is None else dict(env_vars)
        try:
            safe_yaml = audit_and_rewrite_compose_yaml(
                yaml_text,
                self.sandbox,
                stack_name=stack_name,
                create_host_dirs=False,
                out_pending_dirs=pending_host_dirs,
                allow_host_privilege=allow_priv,
                out_host_privilege_findings=findings,
                targets_include_protected_container=self._targets_include_protected_container,
                env_vars=resolved_env,
            )
        except SecurityBoundaryError as exc:
            _dk_log(logging.WARNING, "compose_audit_rejected", stack=stack_name, error_code=exc.code)
            raise
        if findings and not confirm_host_privilege:
            _dk_log(logging.WARNING, "compose_audit_rejected", stack=stack_name, error_code="HOST_PRIVILEGE_CONFIRM_REQUIRED")
            raise self._build_compose_confirm_error(
                stack_name=stack_name,
                findings=findings,
                action_kind=action_kind,
            )
        return safe_yaml, pending_host_dirs, findings, allow_priv

    def deploy_compose_stack(
        self,
        *,
        stack_name: str,
        yaml_text: str,
        env_vars: Any = None,
        confirm_host_privilege: bool = False,
        _operation_id: str | None = None,
        _semaphore_held: bool = False,
        _preaudited: tuple[str, list[str], list[dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        cleaned_stack = self._validate_stack_name(stack_name)
        existing_env = self._load_existing_stack_env(cleaned_stack)
        resolved_env = validate_compose_env_map(env_vars, existing_env=existing_env)

        pre_safe: str | None = None
        pre_pending: list[str] = []
        pre_findings: list[dict[str, Any]] = []
        pre_allow_priv: bool | None = None
        if _preaudited is not None:
            pre_safe, raw_pending, raw_findings, pre_allow_priv = _preaudited
            pre_pending = list(raw_pending)
            pre_findings = list(raw_findings)
        else:
            pre_safe, pre_pending, pre_findings, pre_allow_priv = self._audit_compose_for_deploy(
                stack_name=cleaned_stack,
                yaml_text=yaml_text,
                confirm_host_privilege=confirm_host_privilege,
                env_vars=resolved_env,
            )

        with self._get_stack_lock(cleaned_stack):
            if not _semaphore_held and not self._pull_semaphore.acquire(timeout=0.01):
                active_view = self._find_active_operation(
                    kinds=("pull_image", "compose_up", "compose_pull", "compose_down", "container_upgrade")
                )
                raise OperationConflictError(
                    "PULL_IN_PROGRESS",
                    "当前已有镜像拉取、容器升级或编排任务正在占用网络与存储带宽，请等待其完成后再试",
                    int(HTTPStatus.TOO_MANY_REQUESTS),
                    active_operation=active_view,
                )

            op_id = _operation_id
            owns_op = False
            try:
                if op_id is None:
                    op_id, _ = self._create_operation(kind="compose_up", target=cleaned_stack)
                    owns_op = True
            except Exception:
                if not _semaphore_held:
                    self._pull_semaphore.release()
                raise

            try:
                self._update_operation_progress(
                    op_id,
                    stage="校验 Compose 配置与安全策略",
                    progress_mode="indeterminate",
                    detail=f"编排栈：{cleaned_stack}",
                )
                live_host_priv = self.is_host_privilege_enabled()
                if (
                    pre_safe is not None
                    and live_host_priv == pre_allow_priv
                    and not pre_findings
                ):
                    safe_yaml = pre_safe
                    pending_host_dirs = list(pre_pending)
                    host_priv_findings: list[dict[str, Any]] = []
                else:
                    safe_yaml, pending_host_dirs, host_priv_findings, live_host_priv = (
                        self._audit_compose_for_deploy(
                            stack_name=cleaned_stack,
                            yaml_text=yaml_text,
                            confirm_host_privilege=confirm_host_privilege,
                            env_vars=resolved_env,
                        )
                    )

                self._verify_compose_volume_ownership(
                    cleaned_stack,
                    json.loads(safe_yaml),
                    allow_host_privilege=live_host_priv,
                )

                created_bind_dirs: list[Path] = []
                stack_path = self.compose_dir / cleaned_stack
                stack_existed_before = stack_path.exists() or stack_path.is_symlink()
                stack_dir: Path | None = None
                compose_file = stack_path / "compose.yaml"
                source_file = stack_path / "compose.source.yaml"
                env_file = stack_path / ".env"
                candidate_file = stack_path / "compose.candidate.yaml"
                source_candidate_file = stack_path / "compose.source.candidate.yaml"
                env_candidate_file = stack_path / ".env.candidate"
                uncommitted_marker = stack_path / ".uncommitted"
                attempt_file: Path | None = None
                source_attempt_file: Path | None = None
                env_attempt_file: Path | None = None
                had_prior_candidate = False
                had_prior_uncommitted = False
                is_committed_prior = False
                compose_up_succeeded = False

                def _rollback_compose() -> None:
                    if stack_dir is not None:
                        for af in (attempt_file, source_attempt_file, env_attempt_file):
                            if af is not None and not af.is_symlink():
                                af.unlink(missing_ok=True)
                        if not had_prior_candidate:
                            for cf in (candidate_file, source_candidate_file, env_candidate_file):
                                if not cf.is_symlink():
                                    cf.unlink(missing_ok=True)
                        if not is_committed_prior:
                            for committed_f in (compose_file, source_file, env_file):
                                if not committed_f.is_symlink():
                                    committed_f.unlink(missing_ok=True)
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
                    self._update_operation_progress(
                        op_id,
                        stage="准备编排目录与候选配置",
                        progress_mode="indeterminate",
                        detail=f"写入 {cleaned_stack} 候选编排配置",
                    )
                    with self._get_stack_meta_lock(cleaned_stack):
                        for logical_dir in pending_host_dirs:
                            _, host_target = self.sandbox.normalize_logical_and_host_path(logical_dir)
                            rel_segs = host_target.relative_to(self.sandbox.data_root).parts
                            probe = self.sandbox.data_root
                            for seg in rel_segs:
                                probe = probe / seg
                                if not probe.exists() and not probe.is_symlink() and probe not in created_bind_dirs:
                                    created_bind_dirs.append(probe)
                            self.sandbox.ensure_host_dir(logical_dir, validate_new_segments=False)

                        stack_dir = ensure_private_dir(stack_path, mode=0o700)
                        compose_file = stack_dir / "compose.yaml"
                        source_file = stack_dir / "compose.source.yaml"
                        env_file = stack_dir / ".env"
                        candidate_file = stack_dir / "compose.candidate.yaml"
                        source_candidate_file = stack_dir / "compose.source.candidate.yaml"
                        env_candidate_file = stack_dir / ".env.candidate"
                        uncommitted_marker = stack_dir / ".uncommitted"
                        if any(
                            p.is_symlink()
                            for p in (
                                compose_file,
                                source_file,
                                env_file,
                                candidate_file,
                                source_candidate_file,
                                env_candidate_file,
                                uncommitted_marker,
                            )
                        ):
                            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
                        had_prior_candidate = candidate_file.exists()
                        had_prior_uncommitted = uncommitted_marker.exists()
                        is_committed_prior = compose_file.is_file() and not had_prior_uncommitted
                        if not is_committed_prior and not had_prior_uncommitted:
                            atomic_write_private_bytes(uncommitted_marker, b"pending\n", mode=0o600)

                        if had_prior_candidate:
                            token = secrets.token_hex(6)
                            attempt_file = stack_dir / f".compose.attempt.{token}.yaml"
                            source_attempt_file = stack_dir / f".compose.source.attempt.{token}.yaml"
                            env_attempt_file = stack_dir / f".env.attempt.{token}"
                            if any(p.is_symlink() for p in (attempt_file, source_attempt_file, env_attempt_file)):
                                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
                        else:
                            attempt_file = candidate_file
                            source_attempt_file = source_candidate_file
                            env_attempt_file = env_candidate_file

                        atomic_write_private_bytes(attempt_file, safe_yaml.encode("utf-8"), mode=0o600)
                        atomic_write_private_bytes(
                            source_attempt_file,
                            (yaml_text if yaml_text.endswith("\n") else yaml_text + "\n").encode("utf-8"),
                            mode=0o600,
                        )
                        if resolved_env:
                            atomic_write_private_bytes(
                                env_attempt_file,
                                serialize_compose_env(resolved_env),
                                mode=0o600,
                            )
                        else:
                            if not env_attempt_file.is_symlink():
                                env_attempt_file.unlink(missing_ok=True)
                            env_attempt_file = None

                    _, compose_cmd_prefix, managed_engine = self._require_compose_engine()
                    with self._compose_engine_lock if managed_engine else nullcontext():
                        if managed_engine:
                            trusted, _, reason, _, _ = self._verify_managed_compose_binary()
                            if not trusted:
                                raise SecurityBoundaryError("COMPOSE_ENGINE_UNTRUSTED", reason, int(HTTPStatus.FORBIDDEN))
                        if live_host_priv and not self.is_host_privilege_enabled():
                            if host_priv_findings:
                                raise SecurityBoundaryError(
                                    "HOST_PRIVILEGE_REQUIRED", "部署前宿主级权限已撤销", 403,
                                )
                            audit_and_rewrite_compose_yaml(
                                yaml_text,
                                self.sandbox,
                                stack_name=cleaned_stack,
                                create_host_dirs=False,
                                allow_host_privilege=False,
                                targets_include_protected_container=self._targets_include_protected_container,
                                env_vars=resolved_env,
                            )
                            self._verify_compose_volume_ownership(cleaned_stack, json.loads(safe_yaml))
                        self._update_operation_progress(
                            op_id,
                            stage="启动编排容器",
                            progress_mode="indeterminate",
                            detail=f"正在执行 {cleaned_stack} compose up -d",
                        )
                        rc, _, err = self.cmd_runner(
                            [*compose_cmd_prefix, "-f", str(attempt_file), "-p", cleaned_stack, "up", "-d"],
                            180.0,
                        )
                    if rc != 0:
                        raise classify_docker_cli_error(err, "COMPOSE_DEPLOY_FAILED")
                    self._update_operation_progress(
                        op_id,
                        stage="提交正式配置",
                        progress_mode="indeterminate",
                        detail=f"正在提交 {cleaned_stack} 正式配置",
                    )
                    with self._get_stack_meta_lock(cleaned_stack):
                        compose_up_succeeded = True
                        try:
                            os.replace(attempt_file, compose_file)
                            if source_attempt_file is not None and source_attempt_file.is_file():
                                os.replace(source_attempt_file, source_file)
                            if env_attempt_file is not None and env_attempt_file.is_file():
                                os.replace(env_attempt_file, env_file)
                            elif not resolved_env and not env_file.is_symlink():
                                env_file.unlink(missing_ok=True)
                            if os.name == "nt":
                                for f_perm in (compose_file, source_file, env_file):
                                    if f_perm.is_file():
                                        try:
                                            os.chmod(f_perm, 0o600)
                                        except OSError:
                                            pass
                            if attempt_file != candidate_file:
                                for cf in (candidate_file, source_candidate_file, env_candidate_file):
                                    if not cf.is_symlink():
                                        cf.unlink(missing_ok=True)
                            if not uncommitted_marker.is_symlink():
                                uncommitted_marker.unlink(missing_ok=True)
                            for pattern in (".compose.attempt.*.yaml", ".compose.source.attempt.*.yaml", ".env.attempt.*"):
                                for stale in stack_dir.glob(pattern):
                                    if not stale.is_symlink():
                                        stale.unlink(missing_ok=True)
                        except OSError as exc:
                            if attempt_file != candidate_file and attempt_file.is_file() and not candidate_file.is_symlink():
                                try:
                                    os.replace(attempt_file, candidate_file)
                                except OSError:
                                    pass
                            if (
                                source_attempt_file is not None
                                and source_attempt_file != source_candidate_file
                                and source_attempt_file.is_file()
                                and not source_candidate_file.is_symlink()
                            ):
                                try:
                                    os.replace(source_attempt_file, source_candidate_file)
                                except OSError:
                                    pass
                            if (
                                env_attempt_file is not None
                                and env_attempt_file != env_candidate_file
                                and env_attempt_file.is_file()
                                and not env_candidate_file.is_symlink()
                            ):
                                try:
                                    os.replace(env_attempt_file, env_candidate_file)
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
                self._update_operation_progress(
                    op_id,
                    detail=f"Compose 编排栈 {cleaned_stack} 已部署并提交正式配置",
                )
                res = {
                    "ok": True,
                    "stackName": cleaned_stack,
                    "composeStacks": self.list_compose_stacks(),
                    "operationId": op_id,
                    "operationStatus": "succeeded",
                }
                if owns_op:
                    self._finish_operation_success(op_id, res)
                _dk_log(
                    logging.INFO,
                    "compose_deploy_ok",
                    stack=cleaned_stack,
                    host_privilege=bool(host_priv_findings),
                    persist=True,
                )
                return res
            except Exception as exc:
                _dk_log(
                    logging.ERROR,
                    "compose_deploy_failed",
                    stack=cleaned_stack,
                    error_code=getattr(exc, "code", None),
                    exc_type=type(exc).__name__,
                    persist=True,
                )
                if owns_op and op_id is not None:
                    self._finish_operation_error(op_id, exc)
                raise
            finally:
                if not _semaphore_held:
                    self._pull_semaphore.release()

    def start_compose_deploy_operation(
        self,
        *,
        stack_name: str,
        yaml_text: str,
        env_vars: Any = None,
        confirm_host_privilege: bool = False,
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        cleaned_stack = self._validate_stack_name(stack_name)
        existing_env = self._load_existing_stack_env(cleaned_stack)
        resolved_env = validate_compose_env_map(env_vars, existing_env=existing_env)
        safe_yaml, pending_host_dirs, findings, allow_priv = self._audit_compose_for_deploy(
            stack_name=cleaned_stack,
            yaml_text=yaml_text,
            confirm_host_privilege=confirm_host_privilege,
            env_vars=resolved_env,
        )
        if not self._pull_semaphore.acquire(timeout=0.01):
            active_view = self._find_active_operation(
                kinds=("pull_image", "compose_up", "compose_pull", "compose_down", "container_upgrade")
            )
            raise OperationConflictError(
                "PULL_IN_PROGRESS",
                "当前已有镜像拉取、容器升级或编排任务正在占用网络与存储带宽，请等待其完成后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        return self._run_tracked_operation(
            kind="compose_up",
            target=cleaned_stack,
            wait_timeout_sec=wait_timeout_sec,
            release_slot=self._pull_semaphore.release,
            runner_fn=lambda op_id: self.deploy_compose_stack(
                stack_name=cleaned_stack,
                yaml_text=yaml_text,
                env_vars=resolved_env,
                confirm_host_privilege=confirm_host_privilege,
                _operation_id=op_id,
                _semaphore_held=True,
                _preaudited=(safe_yaml, pending_host_dirs, findings, allow_priv),
            ),
        )

    def get_compose_stack(
        self,
        *,
        stack_name: str,
        reveal_env: bool = False,
    ) -> dict[str, Any]:
        cleaned_stack = self._validate_stack_name(stack_name)
        stack_dir = self.compose_dir / cleaned_stack
        with self._get_stack_meta_lock(cleaned_stack):
            if stack_dir.is_symlink():
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
            compose_file = stack_dir / "compose.yaml"
            source_file = stack_dir / "compose.source.yaml"
            candidate_file = stack_dir / "compose.candidate.yaml"
            source_candidate_file = stack_dir / "compose.source.candidate.yaml"
            env_file = stack_dir / ".env"
            uncommitted_marker = stack_dir / ".uncommitted"
            if any(
                p.is_symlink()
                for p in (
                    compose_file,
                    source_file,
                    candidate_file,
                    source_candidate_file,
                    env_file,
                    uncommitted_marker,
                )
            ):
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
            if not stack_dir.is_dir() or not compose_file.is_file() or uncommitted_marker.exists():
                raise SecurityBoundaryError(
                    "COMPOSE_STACK_NOT_FOUND",
                    f"未找到已提交的 Compose 编排栈：{cleaned_stack}",
                    int(HTTPStatus.NOT_FOUND),
                )
            has_source = source_file.is_file()
            yaml_content = (source_file if has_source else compose_file).read_text(encoding="utf-8")
            pending_update = candidate_file.is_file()
            candidate_yaml: str | None = None
            if pending_update:
                cand_src = source_candidate_file if source_candidate_file.is_file() else candidate_file
                try:
                    candidate_yaml = cand_src.read_text(encoding="utf-8")
                except OSError:
                    candidate_yaml = None
            env_map = read_compose_env_file(env_file) if env_file.is_file() else {}
            updated_at = int(compose_file.stat().st_mtime)
            service_count = self._count_compose_services(compose_file)

        live_containers = self._safe_containers_snapshot()
        status, running_count, total_count, linked = self._summarize_stack_containers(cleaned_stack, live_containers)
        stack_summary: dict[str, Any] = {
            "name": cleaned_stack,
            "updatedAt": updated_at,
            "status": status,
            "serviceCount": service_count,
            "runningCount": running_count,
            "totalCount": total_count,
            "hasEnv": len(env_map) > 0,
            "envCount": len(env_map),
            "containers": linked,
        }
        if pending_update:
            stack_summary["pendingUpdate"] = True

        payload: dict[str, Any] = {
            "ok": True,
            "stack": stack_summary,
            "yaml": yaml_content,
            "hasSourceYaml": has_source,
            "pendingUpdate": pending_update,
            "env": format_compose_env_entries(env_map, reveal=reveal_env),
        }
        if candidate_yaml is not None:
            payload["candidateYaml"] = candidate_yaml
        return payload

    def compose_stack_action(
        self,
        *,
        stack_name: str,
        action: str,
    ) -> dict[str, Any]:
        cleaned_stack = self._validate_stack_name(stack_name)
        cleaned_action = (action or "").strip().lower()
        if cleaned_action not in COMPOSE_ACTION_ALLOWED:
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_ACTION",
                "Compose 操作仅支持 start、stop 或 restart",
                int(HTTPStatus.BAD_REQUEST),
            )
        with self._get_stack_lock(cleaned_stack):
            stack_dir = self.compose_dir / cleaned_stack
            compose_file = stack_dir / "compose.yaml"
            uncommitted_marker = stack_dir / ".uncommitted"
            if stack_dir.is_symlink() or compose_file.is_symlink() or uncommitted_marker.is_symlink():
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
            if not stack_dir.is_dir() or not compose_file.is_file() or uncommitted_marker.exists():
                raise SecurityBoundaryError(
                    "COMPOSE_STACK_NOT_FOUND",
                    f"未找到已提交的 Compose 编排栈：{cleaned_stack}",
                    int(HTTPStatus.NOT_FOUND),
                )
            _, compose_cmd_prefix, managed_engine = self._require_compose_engine()
            with self._compose_engine_lock if managed_engine else nullcontext():
                if managed_engine:
                    trusted, _, reason, _, _ = self._verify_managed_compose_binary()
                    if not trusted:
                        raise SecurityBoundaryError("COMPOSE_ENGINE_UNTRUSTED", reason, int(HTTPStatus.FORBIDDEN))
                rc, _, err = self.cmd_runner(
                    [*compose_cmd_prefix, "-f", str(compose_file), "-p", cleaned_stack, cleaned_action],
                    90.0,
                )
            if rc != 0:
                raise classify_docker_cli_error(err, "COMPOSE_ACTION_FAILED")
            self.invalidate_overview_cache()
        containers = self._safe_containers_snapshot()
        stacks = self.list_compose_stacks(containers_snapshot=containers)
        _dk_log(logging.INFO, "compose_action_ok", stack=cleaned_stack, action=cleaned_action, persist=True)
        return {
            "ok": True,
            "stackName": cleaned_stack,
            "action": cleaned_action,
            "composeStacks": stacks,
            "containers": containers,
        }

    def _read_saved_stack_inputs(self, cleaned_stack: str) -> tuple[str, dict[str, str]]:
        stack_dir = self.compose_dir / cleaned_stack
        with self._get_stack_meta_lock(cleaned_stack):
            compose_file = stack_dir / "compose.yaml"
            source_file = stack_dir / "compose.source.yaml"
            env_file = stack_dir / ".env"
            uncommitted_marker = stack_dir / ".uncommitted"
            if any(p.is_symlink() for p in (stack_dir, compose_file, source_file, env_file, uncommitted_marker)):
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
            if not stack_dir.is_dir() or not compose_file.is_file() or uncommitted_marker.exists():
                raise SecurityBoundaryError(
                    "COMPOSE_STACK_NOT_FOUND",
                    f"未找到已提交的 Compose 编排栈：{cleaned_stack}",
                    int(HTTPStatus.NOT_FOUND),
                )
            yaml_text = (source_file if source_file.is_file() else compose_file).read_text(encoding="utf-8")
            env_map = read_compose_env_file(env_file) if env_file.is_file() else {}
            return yaml_text, env_map

    def pull_compose_stack(
        self,
        *,
        stack_name: str,
        confirm_host_privilege: bool = False,
        _operation_id: str | None = None,
        _semaphore_held: bool = False,
        _preaudited: tuple[str, list[str], list[dict[str, Any]], bool, str, dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        cleaned_stack = self._validate_stack_name(stack_name)
        if _preaudited is not None:
            pre_safe, raw_pending, raw_findings, pre_allow_priv, yaml_text, env_map = _preaudited
            pre_pending = list(raw_pending)
            pre_findings = list(raw_findings)
        else:
            yaml_text, env_map = self._read_saved_stack_inputs(cleaned_stack)
            pre_safe, pre_pending, pre_findings, pre_allow_priv = self._audit_compose_for_deploy(
                stack_name=cleaned_stack,
                yaml_text=yaml_text,
                confirm_host_privilege=confirm_host_privilege,
                env_vars=env_map,
                action_kind="compose_pull",
            )

        with self._get_stack_lock(cleaned_stack):
            if not _semaphore_held and not self._pull_semaphore.acquire(timeout=0.01):
                active_view = self._find_active_operation(
                    kinds=("pull_image", "compose_up", "compose_pull", "compose_down", "container_upgrade")
                )
                raise OperationConflictError(
                    "PULL_IN_PROGRESS",
                    "当前已有镜像拉取、容器升级或编排任务正在占用网络与存储带宽，请等待其完成后再试",
                    int(HTTPStatus.TOO_MANY_REQUESTS),
                    active_operation=active_view,
                )

            op_id = _operation_id
            owns_op = False
            try:
                if op_id is None:
                    op_id, _ = self._create_operation(kind="compose_pull", target=cleaned_stack)
                    owns_op = True
            except Exception:
                if not _semaphore_held:
                    self._pull_semaphore.release()
                raise

            try:
                self._update_operation_progress(
                    op_id,
                    stage="校验 Compose 配置与安全策略",
                    progress_mode="indeterminate",
                    detail=f"编排栈：{cleaned_stack}",
                )
                live_host_priv = self.is_host_privilege_enabled()
                if pre_safe is not None and live_host_priv == pre_allow_priv and not pre_findings:
                    safe_yaml = pre_safe
                    pending_host_dirs = list(pre_pending)
                    host_priv_findings: list[dict[str, Any]] = []
                else:
                    safe_yaml, pending_host_dirs, host_priv_findings, live_host_priv = (
                        self._audit_compose_for_deploy(
                            stack_name=cleaned_stack,
                            yaml_text=yaml_text,
                            confirm_host_privilege=confirm_host_privilege,
                            env_vars=env_map,
                            action_kind="compose_pull",
                        )
                    )
                self._verify_compose_volume_ownership(
                    cleaned_stack,
                    json.loads(safe_yaml),
                    allow_host_privilege=live_host_priv,
                )

                stack_dir = self.compose_dir / cleaned_stack
                compose_file = stack_dir / "compose.yaml"
                attempt_file = stack_dir / f".compose.pull.{secrets.token_hex(6)}.yaml"
                try:
                    with self._get_stack_meta_lock(cleaned_stack):
                        if stack_dir.is_symlink() or compose_file.is_symlink() or attempt_file.is_symlink():
                            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
                        for logical_dir in pending_host_dirs:
                            self.sandbox.ensure_host_dir(logical_dir, validate_new_segments=False)
                        atomic_write_private_bytes(attempt_file, safe_yaml.encode("utf-8"), mode=0o600)

                    _, compose_cmd_prefix, managed_engine = self._require_compose_engine()
                    with self._compose_engine_lock if managed_engine else nullcontext():
                        if managed_engine:
                            trusted, _, reason, _, _ = self._verify_managed_compose_binary()
                            if not trusted:
                                raise SecurityBoundaryError("COMPOSE_ENGINE_UNTRUSTED", reason, int(HTTPStatus.FORBIDDEN))
                        if live_host_priv and not self.is_host_privilege_enabled():
                            if host_priv_findings:
                                raise SecurityBoundaryError("HOST_PRIVILEGE_REQUIRED", "拉取更新前宿主级权限已撤销", 403)
                            audit_and_rewrite_compose_yaml(
                                yaml_text,
                                self.sandbox,
                                stack_name=cleaned_stack,
                                create_host_dirs=False,
                                allow_host_privilege=False,
                                targets_include_protected_container=self._targets_include_protected_container,
                                env_vars=env_map,
                            )
                            self._verify_compose_volume_ownership(cleaned_stack, json.loads(safe_yaml))

                        self._update_operation_progress(
                            op_id,
                            stage="拉取编排镜像",
                            progress_mode="indeterminate",
                            detail=f"正在执行 {cleaned_stack} compose pull",
                        )
                        rc_pull, _, err_pull = self.cmd_runner(
                            [*compose_cmd_prefix, "-f", str(attempt_file), "-p", cleaned_stack, "pull"],
                            300.0,
                        )
                        if rc_pull != 0:
                            raise classify_docker_cli_error(err_pull, "COMPOSE_PULL_FAILED")

                        if live_host_priv and not self.is_host_privilege_enabled() and host_priv_findings:
                            raise SecurityBoundaryError("HOST_PRIVILEGE_REQUIRED", "重建部署前宿主级权限已撤销", 403)

                        self._update_operation_progress(
                            op_id,
                            stage="重建并启动编排容器",
                            progress_mode="indeterminate",
                            detail=f"正在执行 {cleaned_stack} compose up -d",
                        )
                        rc_up, _, err_up = self.cmd_runner(
                            [*compose_cmd_prefix, "-f", str(attempt_file), "-p", cleaned_stack, "up", "-d"],
                            180.0,
                        )
                        if rc_up != 0:
                            raise classify_docker_cli_error(err_up, "COMPOSE_DEPLOY_FAILED")

                    with self._get_stack_meta_lock(cleaned_stack):
                        os.replace(attempt_file, compose_file)
                finally:
                    if not attempt_file.is_symlink():
                        attempt_file.unlink(missing_ok=True)

                containers = self._safe_containers_snapshot()
                stacks = self.list_compose_stacks(containers_snapshot=containers)
                res = {
                    "ok": True,
                    "stackName": cleaned_stack,
                    "composeStacks": stacks,
                    "containers": containers,
                    "operationId": op_id,
                    "operationStatus": "succeeded",
                }
                if owns_op:
                    self._finish_operation_success(op_id, res)
                _dk_log(
                    logging.INFO,
                    "compose_pull_ok",
                    stack=cleaned_stack,
                    host_privilege=bool(host_priv_findings),
                    persist=True,
                )
                return res
            except Exception as exc:
                _dk_log(
                    logging.ERROR,
                    "compose_pull_failed",
                    stack=cleaned_stack,
                    error_code=getattr(exc, "code", None),
                    exc_type=type(exc).__name__,
                    persist=True,
                )
                if owns_op and op_id is not None:
                    self._finish_operation_error(op_id, exc)
                raise
            finally:
                if not _semaphore_held:
                    self._pull_semaphore.release()

    def start_compose_pull_operation(
        self,
        *,
        stack_name: str,
        confirm_host_privilege: bool = False,
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        cleaned_stack = self._validate_stack_name(stack_name)
        yaml_text, env_map = self._read_saved_stack_inputs(cleaned_stack)
        safe_yaml, pending_host_dirs, findings, allow_priv = self._audit_compose_for_deploy(
            stack_name=cleaned_stack,
            yaml_text=yaml_text,
            confirm_host_privilege=confirm_host_privilege,
            env_vars=env_map,
            action_kind="compose_pull",
        )
        if not self._pull_semaphore.acquire(timeout=0.01):
            active_view = self._find_active_operation(
                kinds=("pull_image", "compose_up", "compose_pull", "compose_down", "container_upgrade")
            )
            raise OperationConflictError(
                "PULL_IN_PROGRESS",
                "当前已有镜像拉取、容器升级或编排任务正在占用网络与存储带宽，请等待其完成后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        return self._run_tracked_operation(
            kind="compose_pull",
            target=cleaned_stack,
            wait_timeout_sec=wait_timeout_sec,
            release_slot=self._pull_semaphore.release,
            runner_fn=lambda op_id: self.pull_compose_stack(
                stack_name=cleaned_stack,
                confirm_host_privilege=confirm_host_privilege,
                _operation_id=op_id,
                _semaphore_held=True,
                _preaudited=(safe_yaml, pending_host_dirs, findings, allow_priv, yaml_text, env_map),
            ),
        )

    def down_compose_stack(
        self,
        *,
        stack_name: str,
        remove_config: bool = False,
        _operation_id: str | None = None,
        _semaphore_held: bool = False,
    ) -> dict[str, Any]:
        cleaned_stack = self._validate_stack_name(stack_name)
        with self._get_stack_lock(cleaned_stack):
            if not _semaphore_held and not self._pull_semaphore.acquire(timeout=0.01):
                active_view = self._find_active_operation(
                    kinds=("pull_image", "compose_up", "compose_pull", "compose_down", "container_upgrade")
                )
                raise OperationConflictError(
                    "PULL_IN_PROGRESS",
                    "当前已有镜像拉取、容器升级或编排任务正在占用网络与存储带宽，请等待其完成后再试",
                    int(HTTPStatus.TOO_MANY_REQUESTS),
                    active_operation=active_view,
                )

            op_id = _operation_id
            owns_op = False
            try:
                if op_id is None:
                    op_id, _ = self._create_operation(kind="compose_down", target=cleaned_stack)
                    owns_op = True
            except Exception:
                if not _semaphore_held:
                    self._pull_semaphore.release()
                raise

            try:
                stack_dir = self.compose_dir / cleaned_stack
                compose_file = stack_dir / "compose.yaml"
                uncommitted_marker = stack_dir / ".uncommitted"
                if stack_dir.is_symlink() or compose_file.is_symlink() or uncommitted_marker.is_symlink():
                    raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
                if not stack_dir.is_dir() or not compose_file.is_file() or uncommitted_marker.exists():
                    raise SecurityBoundaryError(
                        "COMPOSE_STACK_NOT_FOUND",
                        f"未找到已提交的 Compose 编排栈：{cleaned_stack}",
                        int(HTTPStatus.NOT_FOUND),
                    )

                # Defense-in-depth: never allow compose down to touch protected system container miot_central
                current_containers = self._safe_containers_snapshot()
                for c in current_containers:
                    if (
                        str(c.get("composeProject") or "").strip().lower() == cleaned_stack
                        and (c.get("protectedSystem") or is_protected_container_name(str(c.get("name") or "")))
                    ):
                        raise SecurityBoundaryError(
                            "PROTECTED_CONTAINER",
                            "禁止清理包含系统核心容器 miot_central 的编排栈",
                            int(HTTPStatus.FORBIDDEN),
                        )

                _, compose_cmd_prefix, managed_engine = self._require_compose_engine()
                with self._compose_engine_lock if managed_engine else nullcontext():
                    if managed_engine:
                        trusted, _, reason, _, _ = self._verify_managed_compose_binary()
                        if not trusted:
                            raise SecurityBoundaryError("COMPOSE_ENGINE_UNTRUSTED", reason, int(HTTPStatus.FORBIDDEN))
                    self._update_operation_progress(
                        op_id,
                        stage="停止并清理编排容器与网络",
                        progress_mode="indeterminate",
                        detail=f"正在执行 {cleaned_stack} compose down（保留持久化数据卷）",
                    )
                    # Guardrail: NEVER pass --volumes or -v to compose down.
                    rc, _, err = self.cmd_runner(
                        [*compose_cmd_prefix, "-f", str(compose_file), "-p", cleaned_stack, "down", "--remove-orphans"],
                        120.0,
                    )
                if rc != 0:
                    raise classify_docker_cli_error(err, "COMPOSE_DOWN_FAILED")

                if remove_config:
                    self._update_operation_progress(
                        op_id,
                        stage="移除编排栈托管配置",
                        progress_mode="indeterminate",
                        detail=f"正在移除 {cleaned_stack} 的本地编排文件与 .env",
                    )
                    with self._get_stack_meta_lock(cleaned_stack):
                        known_files = (
                            "compose.yaml",
                            "compose.source.yaml",
                            ".env",
                            "compose.candidate.yaml",
                            "compose.source.candidate.yaml",
                            ".env.candidate",
                            ".uncommitted",
                        )
                        for fname in known_files:
                            fpath = stack_dir / fname
                            if fpath.is_symlink():
                                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
                            fpath.unlink(missing_ok=True)
                        for pattern in (".compose.attempt.*.yaml", ".compose.source.attempt.*.yaml", ".compose.pull.*.yaml", ".env.attempt.*"):
                            for stale in stack_dir.glob(pattern):
                                if not stale.is_symlink():
                                    stale.unlink(missing_ok=True)
                        try:
                            stack_dir.rmdir()
                        except OSError:
                            pass

                containers = self._safe_containers_snapshot()
                stacks = self.list_compose_stacks(containers_snapshot=containers)
                res = {
                    "ok": True,
                    "stackName": cleaned_stack,
                    "removedConfig": bool(remove_config),
                    "composeStacks": stacks,
                    "containers": containers,
                    "operationId": op_id,
                    "operationStatus": "succeeded",
                }
                if owns_op:
                    self._finish_operation_success(op_id, res)
                _dk_log(
                    logging.INFO,
                    "compose_down_ok",
                    stack=cleaned_stack,
                    remove_config=bool(remove_config),
                    persist=True,
                )
                return res
            except Exception as exc:
                _dk_log(
                    logging.ERROR,
                    "compose_down_failed",
                    stack=cleaned_stack,
                    error_code=getattr(exc, "code", None),
                    exc_type=type(exc).__name__,
                    persist=True,
                )
                if owns_op and op_id is not None:
                    self._finish_operation_error(op_id, exc)
                raise
            finally:
                if not _semaphore_held:
                    self._pull_semaphore.release()

    def start_compose_down_operation(
        self,
        *,
        stack_name: str,
        remove_config: bool = False,
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        cleaned_stack = self._validate_stack_name(stack_name)
        stack_dir = self.compose_dir / cleaned_stack
        compose_file = stack_dir / "compose.yaml"
        uncommitted_marker = stack_dir / ".uncommitted"
        if stack_dir.is_symlink() or compose_file.is_symlink() or uncommitted_marker.is_symlink():
            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
        if not stack_dir.is_dir() or not compose_file.is_file() or uncommitted_marker.exists():
            raise SecurityBoundaryError(
                "COMPOSE_STACK_NOT_FOUND",
                f"未找到已提交的 Compose 编排栈：{cleaned_stack}",
                int(HTTPStatus.NOT_FOUND),
            )
        if not self._pull_semaphore.acquire(timeout=0.01):
            active_view = self._find_active_operation(
                kinds=("pull_image", "compose_up", "compose_pull", "compose_down", "container_upgrade")
            )
            raise OperationConflictError(
                "PULL_IN_PROGRESS",
                "当前已有镜像拉取、容器升级或编排任务正在占用网络与存储带宽，请等待其完成后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        return self._run_tracked_operation(
            kind="compose_down",
            target=cleaned_stack,
            wait_timeout_sec=wait_timeout_sec,
            release_slot=self._pull_semaphore.release,
            runner_fn=lambda op_id: self.down_compose_stack(
                stack_name=cleaned_stack,
                remove_config=remove_config,
                _operation_id=op_id,
                _semaphore_held=True,
            ),
        )

    def _container_upgrade_tx_path(self, tx_id: str) -> Path:
        cleaned = (tx_id or "").strip()
        if not UPGRADE_TX_ID_RE.fullmatch(cleaned):
            raise SecurityBoundaryError(
                "INVALID_TRANSACTION_ID",
                "容器升级事务标识格式非法",
                int(HTTPStatus.BAD_REQUEST),
            )
        return self.container_upgrades_dir / f"{cleaned}.json"

    def _save_container_upgrade_tx(self, record: dict[str, Any]) -> None:
        ensure_private_dir(self.container_upgrades_dir, mode=0o700)
        tx_path = self._container_upgrade_tx_path(str(record.get("transactionId") or ""))
        payload = {**record, "updatedAtMs": int(self.wall_clock() * 1000)}
        atomic_write_private_json(tx_path, payload, mode=0o600)

    def _delete_container_upgrade_tx(self, tx_id: str) -> None:
        tx_path = self._container_upgrade_tx_path(tx_id)
        try:
            if tx_path.is_symlink():
                return
            tx_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _load_all_container_upgrade_txs(self) -> list[dict[str, Any]]:
        if not self.container_upgrades_dir.is_dir() or self.container_upgrades_dir.is_symlink():
            return []
        records: list[dict[str, Any]] = []
        for child in sorted(self.container_upgrades_dir.iterdir(), key=lambda p: p.name):
            try:
                if child.is_symlink() or not child.is_file():
                    continue
                if child.suffix != ".json" or not UPGRADE_TX_ID_RE.fullmatch(child.stem):
                    continue
                data = read_private_json(child, default=None)
                if isinstance(data, dict) and data.get("transactionId") == child.stem:
                    records.append(data)
            except (OSError, SecurityBoundaryError):
                continue
        return records

    @staticmethod
    def _try_inspect_container(engine: DockerEngineClient, ref: str) -> dict[str, Any] | None:
        cleaned = (ref or "").strip().lstrip("/")
        if not cleaned:
            return None
        try:
            return engine.inspect_container(cleaned)
        except DockerEngineApiError as exc:
            if exc.status == int(HTTPStatus.NOT_FOUND):
                return None
            raise classify_engine_api_error(exc, "CONTAINER_INSPECT_FAILED") from exc

    def list_pending_container_upgrades(
        self,
        container_rows: list[dict[str, Any]] | None = None,
        container_inspect: Mapping[str, dict[str, Any]] | _ContainerInspectResult | None = None,
    ) -> list[dict[str, Any]]:
        records = self._load_all_container_upgrade_txs()
        if not records:
            return []
        with self._ops_lock:
            active_op_ids = {
                oid for oid, op in self._operations.items() if op.get("status") in ACTIVE_OP_STATUSES
            }
        # Only skip engine.inspect_container when ps actually returned rows; an empty ps
        # list falls back to direct engine inspection so pending-upgrade recovery tests
        # with empty CLI stubs (and edge cases with stale transactions) remain accurate.
        use_snapshot = bool(container_rows)
        inspect_map = (
            container_inspect.items
            if isinstance(container_inspect, _ContainerInspectResult)
            else container_inspect
        )
        rows_by_id: dict[str, dict[str, Any]] = {}
        rows_by_name: dict[str, dict[str, Any]] = {}
        if use_snapshot and container_rows:
            for row in container_rows:
                if not isinstance(row, dict):
                    continue
                cid = str(row.get("ID") or "").strip()
                if cid:
                    rows_by_id[cid] = row
                for alias in _parse_docker_names(row.get("Names")):
                    rows_by_name.setdefault(alias, row)
        engine = None if use_snapshot else self._get_engine_client()
        pending: list[dict[str, Any]] = []
        for tx in records:
            op_id = str(tx.get("operationId") or "").strip()
            if op_id and op_id in active_op_ids:
                continue
            tx_id = str(tx.get("transactionId") or "").strip()
            container_name = str(tx.get("containerName") or "").strip()
            orig_id = str(tx.get("originalContainerId") or "").strip()
            backup_name = str(tx.get("backupContainerName") or "").strip()
            new_id = str(tx.get("newContainerId") or "").strip()

            inspect_unknown = False
            if use_snapshot:
                orig_row = rows_by_id.get(orig_id) if orig_id else (rows_by_name.get(backup_name) if backup_name else None)
                new_row = rows_by_id.get(new_id) if new_id else None
                backup_exists = orig_row is not None
                new_exists = new_row is not None
                if not new_exists:
                    new_state = "unknown"
                else:
                    inspected_new = (inspect_map or {}).get(new_id) if new_id else None
                    if isinstance(inspected_new, dict) and isinstance(inspected_new.get("state"), dict):
                        new_state = _upgrade_state_name(inspected_new["state"])
                    else:
                        raw_ps_state = str((new_row or {}).get("State") or "").strip().lower()
                        new_state = raw_ps_state if raw_ps_state in _DOCKER_PS_STATES else "unknown"
            else:
                assert engine is not None
                try:
                    backup_info = self._try_inspect_container(engine, orig_id)
                    new_info = self._try_inspect_container(engine, new_id)
                except SecurityBoundaryError:
                    # A read-only snapshot must not abort the overview or authorize recovery.
                    backup_info = new_info = None
                    inspect_unknown = True
                if backup_info is not None and str(backup_info.get("Id") or "").strip() != orig_id:
                    backup_info = None
                if new_info is not None and str(new_info.get("Id") or "").strip() != new_id:
                    new_info = None
                backup_exists = backup_info is not None
                new_exists = new_info is not None
                new_state = _upgrade_state_name((new_info or {}).get("State"))
            pending.append(
                {
                    "transactionId": tx_id,
                    "containerName": container_name,
                    "originalImage": str(tx.get("originalImage") or ""),
                    "targetImage": str(tx.get("targetImage") or ""),
                    "backupContainerName": backup_name,
                    "originalContainerId": orig_id,
                    "newContainerId": new_id,
                    "wasRunning": bool(tx.get("wasRunning")),
                    "stage": str(tx.get("stage") or "unknown"),
                    "updatedAtMs": int(tx.get("updatedAtMs") or 0),
                    "inspectUnknown": inspect_unknown,
                    "backupExists": backup_exists,
                    "newContainerExists": new_exists,
                    "newContainerRunning": new_state == "running",
                    "newContainerState": new_state,
                    "canRollback": backup_exists,
                    "canFinalize": new_exists and (not backup_exists or new_state not in ("unknown", "removing")),
                    "lastError": str(tx.get("lastError") or ""),
                }
            )
        return pending

    def _prepare_container_upgrade(
        self,
        *,
        container_id: str,
        target_image: str = "",
        confirm_high_risk_upgrade: bool = False,
    ) -> dict[str, Any]:
        cleaned_ref = self._validate_container_ref(container_id)
        engine = self._get_engine_client()
        try:
            old_inspect = engine.inspect_container(cleaned_ref)
        except DockerEngineApiError as exc:
            raise classify_engine_api_error(exc, "CONTAINER_INSPECT_FAILED") from exc

        container_name = str(old_inspect.get("Name") or "").strip().lstrip("/") or cleaned_ref
        old_cid = str(old_inspect.get("Id") or "").strip()
        old_cfg = old_inspect.get("Config") or {}
        if (old_inspect.get("HostConfig") or {}).get("AutoRemove") is True:
            raise SecurityBoundaryError("AUTO_REMOVE_CONTAINER_UNSUPPORTED",
                "自动删除容器无法保留旧实例进行升级回滚", int(HTTPStatus.CONFLICT))
        labels = old_cfg.get("Labels") if isinstance(old_cfg.get("Labels"), dict) else {}

        if is_protected_container_name(container_name) or is_protected_container_name(cleaned_ref):
            raise SecurityBoundaryError(
                "PROTECTED_CONTAINER",
                "系统核心守护容器 miot_central 受保护，禁止单容器重建升级",
                int(HTTPStatus.FORBIDDEN),
            )
        managed_hub = (
            str(labels.get(MANAGED_CONTAINER_LABEL_KEY) or "").strip().lower() == "true"
            or str(labels.get("io.xiaomi.pluginhub.managed") or "").strip().lower() == "true"
        )
        if managed_hub:
            raise SecurityBoundaryError(
                "MANAGED_PLUGIN_CONTAINER",
                f"容器 {container_name} 由插件托管，请前往对应插件工作台管理或升级",
                int(HTTPStatus.FORBIDDEN),
            )
        if BACKUP_NAME_MARKER in container_name:
            raise SecurityBoundaryError(
                "UPGRADE_BACKUP_CONTAINER",
                f"容器 {container_name} 为升级备份残留容器，请通过顶部「未完成升级恢复」横幅处理",
                int(HTTPStatus.CONFLICT),
            )
        compose_project = str(labels.get("com.docker.compose.project") or "").strip()
        if compose_project:
            raise SecurityBoundaryError(
                "COMPOSE_CONTAINER_UNSUPPORTED",
                f"容器 {container_name} 属于 Compose 编排栈「{compose_project}」，请在「Compose 编排」页更新",
                int(HTTPStatus.CONFLICT),
            )
        if any(
            str(tx.get("containerName") or "") == container_name
            or str(tx.get("originalContainerId") or "") == old_cid
            for tx in self._load_all_container_upgrade_txs()
        ):
            raise SecurityBoundaryError(
                "UPGRADE_PENDING_RECOVERY",
                f"容器 {container_name} 存在未完成的升级事务记录，请先在顶部恢复横幅中选择回滚或确认完成",
                int(HTTPStatus.CONFLICT),
            )

        resolved_image = (target_image or "").strip() or str(old_cfg.get("Image") or "").strip()
        if not resolved_image or not IMAGE_REF_RE.fullmatch(resolved_image) or resolved_image.startswith("-"):
            raise SecurityBoundaryError(
                "INVALID_IMAGE_REF",
                "目标镜像名称或标签格式非法",
                int(HTTPStatus.BAD_REQUEST),
            )

        collector = _HostPrivilegeFindingsCollector()
        findings = collect_container_upgrade_risk_findings(
            old_inspect,
            collector=collector,
            is_high_risk_host_mount_fn=_is_high_risk_host_mount,
            allowed_caps=ALLOWED_CAPS,
            dangerous_caps=DANGEROUS_CAPS,
            host_affecting_bind_modes=HOST_AFFECTING_BIND_MODES,
            owner_id=self.sandbox.owner_id,
        )
        if findings and not confirm_high_risk_upgrade:
            raise ContainerUpgradeConfirmationRequired(
                f"容器 {container_name} 当前启用了宿主级高权限能力或敏感宿主机挂载，请核对风险并确认后继续升级",
                container_id=old_cid[:12] if len(old_cid) > 12 else old_cid,
                container_name=container_name,
                target_image=resolved_image,
                findings=findings,
            )

        return {
            "containerName": container_name,
            "oldCid": old_cid,
            "oldImage": str(old_cfg.get("Image") or ""),
            "targetImage": resolved_image,
            "oldInspect": old_inspect,
        }

    def upgrade_container(
        self,
        *,
        container_id: str,
        target_image: str = "",
        confirm_high_risk_upgrade: bool = False,
        force_recreate: bool = False,
        _operation_id: str | None = None,
        _semaphore_held: bool = False,
        _prepared: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        prep = (
            _prepared
            if _prepared is not None
            else self._prepare_container_upgrade(
                container_id=container_id,
                target_image=target_image,
                confirm_high_risk_upgrade=confirm_high_risk_upgrade,
            )
        )
        container_name = prep["containerName"]
        old_cid = prep["oldCid"]
        old_image = prep["oldImage"]
        resolved_image = prep["targetImage"]

        if not _semaphore_held and not self._pull_semaphore.acquire(timeout=0.01):
            active_view = self._find_active_operation(kinds=("pull_image", "compose_up", "container_upgrade"))
            raise OperationConflictError(
                "PULL_IN_PROGRESS",
                "当前已有镜像拉取、容器升级或编排部署任务正在占用网络与存储带宽，请等待其完成后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )

        op_id = _operation_id
        owns_op = False
        engine = self._get_engine_client()
        tx_id = f"dk-upg-{secrets.token_hex(6)}"
        tx_record: dict[str, Any] | None = None

        try:
            if op_id is None:
                op_id, _ = self._create_operation(kind="container_upgrade", target=container_name)
                owns_op = True
            try:
                norm_ref = self._pull_docker_image_with_progress(resolved_image, op_id)

                self._update_operation_progress(
                    op_id,
                    stage="比对新旧镜像摘要",
                    progress_mode="indeterminate",
                    detail=f"正在核对 {resolved_image} 镜像摘要",
                )
                try:
                    new_img_inspect = engine.inspect_image(resolved_image)
                except DockerEngineApiError as exc:
                    raise classify_engine_api_error(exc, "IMAGE_INSPECT_FAILED") from exc
                new_image_id = str(new_img_inspect.get("Id") or "").strip()

                try:
                    old_inspect = engine.inspect_container(old_cid)
                except DockerEngineApiError as exc:
                    raise classify_engine_api_error(exc, "CONTAINER_INSPECT_FAILED") from exc
                old_image_id = str(old_inspect.get("Image") or "").strip()

                if new_image_id and old_image_id and new_image_id == old_image_id and not force_recreate:
                    summary = f"容器 {container_name} 已运行目标最新镜像，无需重建。"
                    self._update_operation_progress(
                        op_id,
                        stage="镜像已是最新",
                        progress_mode="determinate",
                        percent=100.0,
                        detail=summary,
                    )
                    res = {
                        "ok": True,
                        "containerName": container_name,
                        "oldContainerId": old_cid,
                        "newContainerId": old_cid,
                        "oldImage": old_image,
                        "targetImage": resolved_image,
                        "pulledImage": norm_ref,
                        "oldImageId": old_image_id,
                        "newImageId": new_image_id,
                        "upToDate": True,
                        "recreated": False,
                        "oldImageRetained": True,
                        "healthVerificationMode": "up_to_date",
                        "healthVerificationSummary": summary,
                        "containers": self.list_containers(),
                        "operationId": op_id,
                        "operationStatus": "succeeded",
                    }
                    if owns_op:
                        self._finish_operation_success(op_id, res)
                    return res

                old_img_inspect: dict[str, Any] | None = None
                if old_image_id:
                    try:
                        old_img_inspect = engine.inspect_image(old_image_id)
                    except (DockerEngineApiError, SecurityBoundaryError):
                        old_img_inspect = None

                create_body, extra_networks = build_recreate_spec(old_inspect, old_img_inspect, resolved_image)
                old_state = old_inspect.get("State")
                was_running = _matches_upgrade_state(old_state, running=True)
                if not was_running and not _matches_upgrade_state(old_state, running=False):
                    raise SecurityBoundaryError("CONTAINER_STATE_CONFLICT",
                        "原容器不处于正常运行或停止状态，未执行重建；请确认容器状态后重试", int(HTTPStatus.CONFLICT))
                backup_name = f"{container_name}{BACKUP_NAME_MARKER}{(old_cid[:6] or tx_id[-6:])}"
                tx_record = {
                    "transactionId": tx_id,
                    "operationId": op_id,
                    "containerName": container_name,
                    "backupContainerName": backup_name,
                    "originalContainerId": old_cid,
                    "newContainerId": "",
                    "originalImage": old_image,
                    "targetImage": resolved_image,
                    "oldImageId": old_image_id,
                    "newImageId": new_image_id,
                    "wasRunning": was_running,
                    "stoppedOld": False,
                    "renamedOld": False,
                    "stage": "prepared",
                    "lastError": "",
                }
                self._save_container_upgrade_tx(tx_record)

                mutation_attempted = False
                try:
                    if was_running:
                        self._update_operation_progress(
                            op_id,
                            stage="停止旧容器",
                            progress_mode="determinate",
                            percent=35.0,
                            detail=f"正在停止 {container_name} 以保留卷数据一致性",
                        )
                        mutation_attempted = True
                        engine.stop_container(old_cid, timeout_sec=15)
                        tx_record["stoppedOld"] = True
                        tx_record["stage"] = "old_stopped"
                        self._save_container_upgrade_tx(tx_record)

                    self._update_operation_progress(
                        op_id,
                        stage="备份重命名旧容器",
                        progress_mode="determinate",
                        percent=45.0,
                        detail=f"将旧容器重命名为 {backup_name}",
                    )
                    mutation_attempted = True
                    engine.rename_container(old_cid, backup_name)
                    tx_record["renamedOld"] = True
                    tx_record["stage"] = "old_renamed"
                    self._save_container_upgrade_tx(tx_record)

                    self._update_operation_progress(
                        op_id,
                        stage="按原配置重建新容器",
                        progress_mode="determinate",
                        percent=55.0,
                        detail=f"基于 {resolved_image} 创建新容器 {container_name}",
                    )
                    new_cid = engine.create_container(container_name, create_body)
                    tx_record["newContainerId"] = new_cid
                    tx_record["stage"] = "new_created"
                    self._save_container_upgrade_tx(tx_record)

                    for net_name, ep_cfg in extra_networks:
                        engine.connect_network(net_name, new_cid, ep_cfg)

                    if was_running:
                        self._update_operation_progress(
                            op_id,
                            stage="启动新容器",
                            progress_mode="determinate",
                            percent=62.0,
                            detail=f"正在启动新容器 {container_name}",
                        )
                        engine.start_container(new_cid)
                        tx_record["stage"] = "new_started"
                        self._save_container_upgrade_tx(tx_record)

                        new_inspect = engine.inspect_container(new_cid)
                        has_hc, wait_budget = compute_healthcheck_timeout_sec(new_inspect)
                        if not has_hc:
                            wait_budget = self._no_healthcheck_stability_sec
                        tx_record["stage"] = "verifying"
                        self._save_container_upgrade_tx(tx_record)

                        wait_start = self.monotonic_clock()
                        while True:
                            cur_inspect = engine.inspect_container(new_cid)
                            cur_state = cur_inspect.get("State") or {}
                            is_oom = bool(cur_state.get("OOMKilled"))
                            restart_count = int(cur_inspect.get("RestartCount") or cur_state.get("RestartCount") or 0)
                            exit_code = int(cur_state.get("ExitCode") or 0)
                            if is_oom or restart_count > 0 or not _matches_upgrade_state(cur_state, running=True):
                                detail = (
                                    "新容器触发 OOM 内存溢出被终止"
                                    if is_oom
                                    else f"新容器不再正常运行（status={cur_state.get('Status')}, exitCode={exit_code}, restartCount={restart_count}）"
                                )
                                raise SecurityBoundaryError(
                                    "NEW_CONTAINER_UNHEALTHY",
                                    detail,
                                    int(HTTPStatus.BAD_GATEWAY),
                                )
                            elapsed = max(0.0, self.monotonic_clock() - wait_start)
                            if has_hc:
                                health_obj = cur_state.get("Health")
                                health_status = str((health_obj or {}).get("Status") or "").strip().lower()
                                if health_status == "healthy":
                                    break
                                if health_status == "unhealthy":
                                    raise SecurityBoundaryError(
                                        "NEW_CONTAINER_UNHEALTHY",
                                        "新容器 HEALTHCHECK 状态报告为 unhealthy",
                                        int(HTTPStatus.BAD_GATEWAY),
                                    )
                                if elapsed >= wait_budget:
                                    raise SecurityBoundaryError(
                                        "NEW_CONTAINER_HEALTH_TIMEOUT",
                                        f"等待新容器 HEALTHCHECK 健康就绪超时（{int(wait_budget)} 秒内仍为 {health_status or 'starting'}）",
                                        int(HTTPStatus.GATEWAY_TIMEOUT),
                                    )
                                remaining = max(0, math.ceil(wait_budget - elapsed))
                                pct = 65.0 + min(30.0, (elapsed / max(1.0, wait_budget)) * 30.0)
                                self._update_operation_progress(
                                    op_id,
                                    stage="等待 HEALTHCHECK 健康就绪",
                                    progress_mode="determinate",
                                    percent=pct,
                                    detail=f"当前健康状态：{health_status or 'starting'}（剩余上限 {remaining} 秒）",
                                )
                            else:
                                if elapsed >= wait_budget:
                                    break
                                remaining = max(0, math.ceil(wait_budget - elapsed))
                                pct = 65.0 + min(30.0, (elapsed / max(1.0, wait_budget)) * 30.0)
                                self._update_operation_progress(
                                    op_id,
                                    stage="核验进程稳定运行",
                                    progress_mode="determinate",
                                    percent=pct,
                                    detail=f"该镜像未定义 HEALTHCHECK，正在观测 15 秒运行稳定性（剩余 {remaining} 秒）",
                                )
                            sleep_slice = min(self._upgrade_poll_interval_sec, max(0.001, wait_budget - elapsed))
                            self._sleep_fn(sleep_slice)

                        if has_hc:
                            health_mode = "healthcheck"
                            health_summary = (
                                f"容器 {container_name} 已通过 HEALTHCHECK 健康检查，旧备份容器已清理（旧镜像已保留）。"
                            )
                        else:
                            health_mode = "running_stability_15s"
                            health_summary = (
                                f"容器 {container_name} 升级完成：该镜像未定义 HEALTHCHECK，"
                                "已按 15 秒稳定运行核验通过（非应用层健康检查），旧备份容器已清理（旧镜像已保留）。"
                            )
                    else:
                        if not _matches_upgrade_state(engine.inspect_container(new_cid).get("State"), running=False):
                            raise SecurityBoundaryError("NEW_CONTAINER_STATE_CHANGED",
                                "重建后的容器未保持停止状态", int(HTTPStatus.CONFLICT))
                        health_mode = "stopped_recreated"
                        health_summary = (
                            f"容器 {container_name} 升级前处于停止状态，已按新镜像原地重建并保持停止，"
                            "旧备份容器已清理（旧镜像已保留）。"
                        )
                except Exception as mut_exc:
                    mutated = bool(
                        tx_record
                        and (tx_record.get("stoppedOld") or tx_record.get("renamedOld") or tx_record.get("newContainerId"))
                    )
                    if not mutated:
                        if tx_record is not None:
                            try:
                                current = self._try_inspect_container(engine, old_cid) if mutation_attempted else None
                            except SecurityBoundaryError:
                                current = None  # Unknown postcondition; retain the transaction below.
                            confirmed_unchanged = current is not None and (
                                str(current.get("Id") or "").strip() == old_cid
                                and str(current.get("Name") or "").lstrip("/") == container_name
                                and _matches_upgrade_state(current.get("State"), running=was_running)
                            )
                            if mutation_attempted and not confirmed_unchanged:
                                # A timed-out response is not a failed operation.
                                # Retain the transaction for explicit recovery.
                                raise SecurityBoundaryError(
                                    "CONTAINER_UPGRADE_RECOVERY_REQUIRED",
                                    "容器变更结果尚未确认，请通过未完成升级恢复入口处理", int(HTTPStatus.CONFLICT),
                                ) from mut_exc
                            self._delete_container_upgrade_tx(tx_id)
                        if isinstance(mut_exc, DockerEngineApiError):
                            raise classify_engine_api_error(mut_exc, "CONTAINER_UPGRADE_FAILED") from mut_exc
                        raise
                    reason_text = (
                        mut_exc.message
                        if isinstance(mut_exc, (SecurityBoundaryError, DockerEngineApiError))
                        else str(mut_exc) or type(mut_exc).__name__
                    )
                    self._update_operation_progress(
                        op_id,
                        stage="核验失败，正在自动回滚",
                        progress_mode="indeterminate",
                        detail=f"正在回滚容器 {container_name}：{reason_text}",
                    )
                    tx_record["stage"] = "rolling_back"
                    tx_record["lastError"] = reason_text
                    self._save_container_upgrade_tx(tx_record)
                    try:
                        self._apply_upgrade_recovery(engine, tx_record, "rollback")
                    except Exception as rb_exc:
                        rb_text = (
                            rb_exc.message
                            if isinstance(rb_exc, (SecurityBoundaryError, DockerEngineApiError))
                            else str(rb_exc) or type(rb_exc).__name__
                        )
                        tx_record["stage"] = "rollback_failed"
                        tx_record["lastError"] = f"升级失败：{reason_text}；自动回滚失败：{rb_text}"
                        self._save_container_upgrade_tx(tx_record)
                        _dk_log(
                            logging.ERROR,
                            "container_upgrade_rollback_failed",
                            container=container_name,
                            error=rb_text,
                            persist=True,
                        )
                        raise SecurityBoundaryError(
                            "CONTAINER_UPGRADE_ROLLBACK_FAILED",
                            f"容器 {container_name} 升级失败（{reason_text}），且自动回滚未完全成功（{rb_text}）。请使用顶部「未完成升级恢复」横幅手动处理。",
                            int(HTTPStatus.INTERNAL_SERVER_ERROR),
                        ) from rb_exc

                    self._delete_container_upgrade_tx(tx_id)
                    _dk_log(
                        logging.WARNING,
                        "container_upgrade_rolled_back",
                        container=container_name,
                        reason=reason_text,
                        persist=True,
                    )
                    raise SecurityBoundaryError(
                        "CONTAINER_UPGRADE_ROLLED_BACK",
                        f"容器 {container_name} 升级失败（{reason_text}），已自动回滚并恢复原容器与旧镜像（{UPGRADE_VOLUME_NON_ROLLBACK_WARNING}）",
                        int(HTTPStatus.BAD_GATEWAY),
                    ) from mut_exc

                self._update_operation_progress(
                    op_id,
                    stage="清理旧备份容器",
                    progress_mode="determinate",
                    percent=97.0,
                    detail=f"正在移除备份容器 {backup_name}（保留旧镜像）",
                )
                try:
                    engine.remove_container(old_cid, force=True)
                except DockerEngineApiError as exc:
                    if exc.status != int(HTTPStatus.NOT_FOUND):
                        raise classify_engine_api_error(exc, "BACKUP_CLEANUP_FAILED") from exc
                self._delete_container_upgrade_tx(tx_id)

                self._update_operation_progress(
                    op_id,
                    stage="升级完成",
                    progress_mode="determinate",
                    percent=100.0,
                    detail=health_summary,
                )
                res = {
                    "ok": True,
                    "containerName": container_name,
                    "oldContainerId": old_cid,
                    "newContainerId": new_cid,
                    "oldImage": old_image,
                    "targetImage": resolved_image,
                    "pulledImage": norm_ref,
                    "oldImageId": old_image_id,
                    "newImageId": new_image_id,
                    "upToDate": False,
                    "recreated": True,
                    "oldImageRetained": True,
                    "healthVerificationMode": health_mode,
                    "healthVerificationSummary": health_summary,
                    "containers": self.list_containers(),
                    "operationId": op_id,
                    "operationStatus": "succeeded",
                }
                if owns_op:
                    self._finish_operation_success(op_id, res)
                _dk_log(
                    logging.INFO,
                    "container_upgrade_ok",
                    container=container_name,
                    target_image=resolved_image,
                    verification=health_mode,
                    persist=True,
                )
                return res
            except Exception as exc:
                _dk_log(
                    logging.ERROR,
                    "container_upgrade_failed",
                    container=container_name,
                    target_image=resolved_image,
                    error_code=getattr(exc, "code", None),
                    exc_type=type(exc).__name__,
                )
                if owns_op and op_id is not None:
                    self._finish_operation_error(op_id, exc)
                raise
        finally:
            if not _semaphore_held:
                self._pull_semaphore.release()

    def start_container_upgrade_operation(
        self,
        *,
        container_id: str,
        target_image: str = "",
        confirm_high_risk_upgrade: bool = False,
        force_recreate: bool = False,
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        prep = self._prepare_container_upgrade(
            container_id=container_id,
            target_image=target_image,
            confirm_high_risk_upgrade=confirm_high_risk_upgrade,
        )
        container_name = prep["containerName"]
        if not self._pull_semaphore.acquire(timeout=0.01):
            active_view = self._find_active_operation(kinds=("pull_image", "compose_up", "container_upgrade"))
            raise OperationConflictError(
                "PULL_IN_PROGRESS",
                "当前已有镜像拉取、容器升级或编排部署任务正在占用网络与存储带宽，请等待其完成后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        return self._run_tracked_operation(
            kind="container_upgrade",
            target=container_name,
            wait_timeout_sec=wait_timeout_sec,
            release_slot=self._pull_semaphore.release,
            runner_fn=lambda op_id: self.upgrade_container(
                container_id=container_name,
                target_image=prep["targetImage"],
                confirm_high_risk_upgrade=confirm_high_risk_upgrade,
                force_recreate=force_recreate,
                _operation_id=op_id,
                _semaphore_held=True,
                _prepared=prep,
            ),
        )

    def recover_container_upgrade(
        self,
        *,
        transaction_id: str,
        action: str,
        confirmed_state: str = "",
    ) -> dict[str, Any]:
        cleaned_action = (action or "").strip().lower()
        if cleaned_action not in ("rollback", "finalize"):
            raise SecurityBoundaryError(
                "INVALID_RECOVERY_ACTION",
                "恢复动作仅支持 rollback 或 finalize",
                int(HTTPStatus.BAD_REQUEST),
            )
        tx_path = self._container_upgrade_tx_path(transaction_id)
        # Reserve the transaction before reading it. Never hold _ops_lock over
        # Docker calls; independent transactions and status queries stay live.
        with self._ops_lock:
            if tx_path.stem in self._recovering_upgrade_ids:
                raise SecurityBoundaryError("UPGRADE_OPERATION_ACTIVE", "该升级事务正在恢复中", int(HTTPStatus.CONFLICT))
            self._recovering_upgrade_ids.add(tx_path.stem)
        try:
            return self._recover_container_upgrade(tx_path, cleaned_action, confirmed_state)
        finally:
            with self._ops_lock:
                self._recovering_upgrade_ids.discard(tx_path.stem)

    def _recover_container_upgrade(self, tx_path: Path, action: str, confirmed_state: str) -> dict[str, Any]:
        tx = read_private_json(tx_path, default=None) if tx_path.is_file() and not tx_path.is_symlink() else None
        if not isinstance(tx, dict) or tx.get("transactionId") != tx_path.stem:
            raise SecurityBoundaryError(
                "UPGRADE_TRANSACTION_NOT_FOUND",
                "未找到对应的待恢复升级事务记录",
                int(HTTPStatus.NOT_FOUND),
            )
        op_id = str(tx.get("operationId") or "").strip()
        if op_id:
            with self._ops_lock:
                op = self._operations.get(op_id)
                if op is not None and op.get("status") in ACTIVE_OP_STATUSES:
                    raise SecurityBoundaryError(
                        "UPGRADE_OPERATION_ACTIVE",
                        "该升级任务当前仍在运行中，请等待其结束后再执行恢复",
                        int(HTTPStatus.CONFLICT),
                    )

        try:
            self._apply_upgrade_recovery(self._get_engine_client(), tx, action, confirmed_state)
            self._delete_container_upgrade_tx(tx_path.stem)
        finally:
            self.invalidate_overview_cache()
        container_name = str(tx.get("containerName") or "").strip()
        _dk_log(logging.INFO, "container_upgrade_recovered_" + action, container=container_name, persist=True)
        result = {"ok": True, "transactionId": tx_path.stem, "action": action, "containerName": container_name}
        # Recovery is committed. A failed snapshot is neither a failed action nor an empty list.
        for field, refresh in (("pendingContainerUpgrades", self.list_pending_container_upgrades),
                               ("containers", self.list_containers)):
            try:
                result[field] = refresh()
            except (SecurityBoundaryError, OSError):
                _dk_log(logging.WARNING, "container_upgrade_recovery_refresh_failed", field=field)
        return result

    def _apply_upgrade_recovery(self, engine: DockerEngineClient, tx: dict[str, Any], action: str,
                                confirmed_state: str = "") -> None:
        container_name = str(tx.get("containerName") or "").strip()
        orig_id = str(tx.get("originalContainerId") or "").strip()
        backup_name = str(tx.get("backupContainerName") or "").strip()
        new_id = str(tx.get("newContainerId") or "").strip()
        was_running = bool(tx.get("wasRunning"))

        backup_info = self._try_inspect_container(engine, orig_id)
        new_info = self._try_inspect_container(engine, new_id) if new_id else None
        backup_changed = backup_info is not None and (
            backup_info.get("Id") != orig_id or
            str(backup_info.get("Name") or "").lstrip("/") not in {container_name, backup_name}
        )
        replacement_changed = new_info is not None and (
            new_info.get("Id") != new_id or
            str(new_info.get("Name") or "").lstrip("/") != container_name or new_id == orig_id
        )
        if backup_changed or replacement_changed:
            raise SecurityBoundaryError("RECOVERY_CONTAINER_CONFLICT",
                "容器身份或名称已变更，升级事务已保留", int(HTTPStatus.CONFLICT))
        # A name may now belong to an independent container. A missing or
        # uncommitted ID does not authorize removing that container.
        occupant = self._try_inspect_container(engine, container_name)
        if occupant is not None and occupant.get("Id") not in {orig_id, new_id}:
            raise SecurityBoundaryError("RECOVERY_CONTAINER_CONFLICT",
                "恢复目标名称已被其他容器占用，请先手动处理，升级事务已保留", int(HTTPStatus.CONFLICT))

        if action == "rollback":
            if backup_info is None:
                raise SecurityBoundaryError(
                    "BACKUP_CONTAINER_MISSING",
                    "未检测到原备份容器，无法自动回滚；若新容器正常，请选择「确认保留新容器并清理备份」",
                    int(HTTPStatus.CONFLICT),
                )
            if new_info is not None:
                try:
                    engine.stop_container(new_id, timeout_sec=5)
                except (DockerEngineApiError, SecurityBoundaryError):
                    pass  # force-remove the verified replacement, never the occupant by name
                try:
                    engine.remove_container(new_id, force=True)
                except DockerEngineApiError as exc:
                    if exc.status != int(HTTPStatus.NOT_FOUND):
                        raise classify_engine_api_error(exc, "RECOVER_ROLLBACK_FAILED") from exc
            # Inspect actual state, not the last acknowledged mutation: Docker
            # can rename the old container and then lose its response.
            try:
                if str(backup_info["Name"]).lstrip("/") != container_name:
                    engine.rename_container(orig_id, container_name)
                if bool((backup_info.get("State") or {}).get("Running")) != was_running:
                    if was_running:
                        engine.start_container(orig_id)
                    else:
                        engine.stop_container(orig_id, timeout_sec=5)
            except DockerEngineApiError as exc:
                raise classify_engine_api_error(exc, "RECOVER_ROLLBACK_FAILED") from exc
            restored = self._try_inspect_container(engine, orig_id)
            if (not restored or restored.get("Id") != orig_id or
                    str(restored.get("Name") or "").lstrip("/") != container_name or
                    not _matches_upgrade_state(restored.get("State"), running=was_running)):
                raise SecurityBoundaryError("RECOVER_ROLLBACK_FAILED",
                    "未能确认原容器的名称与运行状态，升级事务已保留", int(HTTPStatus.CONFLICT))
        else:
            if new_info is None or not occupant or occupant.get("Id") != new_id:
                raise SecurityBoundaryError(
                    "NEW_CONTAINER_MISSING",
                    "未检测到重建后的新容器，请选择「回滚到旧容器」以恢复原服务",
                    int(HTTPStatus.CONFLICT),
                )
            if backup_info is not None:
                state = occupant.get("State")
                status = _upgrade_state_name(state)
                if not _matches_upgrade_state(state, running=was_running) and (
                    status in ("unknown", "removing") or confirmed_state != status
                ):
                    raise SecurityBoundaryError("RECOVERY_STATE_CHANGED",
                        "新容器与升级前状态不符，已保留旧备份；请刷新并核对新容器状态", int(HTTPStatus.CONFLICT))
                try:
                    engine.remove_container(orig_id, force=True)
                except DockerEngineApiError as exc:
                    if exc.status != int(HTTPStatus.NOT_FOUND):
                        raise classify_engine_api_error(exc, "RECOVER_FINALIZE_FAILED") from exc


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
            update_readiness_provider=(None if health_only else backend.update_readiness),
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
        if sub_path in ("/api/volumes", "/api/networks"):
            if not self._require_auth(mutate=False):
                return
            kind = "volume" if sub_path == "/api/volumes" else "network"
            self._send_json(HTTPStatus.OK, {"ok": True, **self.dk_server.backend.list_storage_topology(kind)})
            return
        if sub_path == "/api/compose/engine":
            if not self._require_auth(mutate=False):
                return
            raw_refresh = (params.get("refresh", [""])[0] or "").strip().lower()
            force_refresh = raw_refresh in ("1", "true", "yes")
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "composeEngine": self.dk_server.backend.detect_compose_engine(force=force_refresh)},
            )
            return
        if sub_path == "/api/compose/stack":
            if not self._require_auth(mutate=False):
                return
            stack_name = (params.get("name", [""])[0] or "").strip()
            raw_reveal = (params.get("reveal", ["0"])[0] or "0").strip().lower()
            reveal_env = raw_reveal in {"1", "true", "yes"}
            self._send_json(
                HTTPStatus.OK,
                self.dk_server.backend.get_compose_stack(
                    stack_name=stack_name,
                    reveal_env=reveal_env,
                ),
            )
            return
        if sub_path == "/api/host-privilege":
            if not self._require_auth(mutate=False):
                return
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "hostPrivilege": self.dk_server.backend.get_host_privilege_status()},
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
            raw_timestamps = (params.get("timestamps", [""])[0] or "").strip()
            if not raw_timestamps:
                timestamps = False
            elif raw_timestamps.startswith("-"):
                raise SecurityBoundaryError(
                    "INVALID_TIMESTAMPS",
                    "timestamps 参数仅允许 0 / 1 / true / false",
                    int(HTTPStatus.BAD_REQUEST),
                )
            elif raw_timestamps.lower() in {"1", "true"}:
                timestamps = True
            elif raw_timestamps.lower() in {"0", "false"}:
                timestamps = False
            else:
                raise SecurityBoundaryError(
                    "INVALID_TIMESTAMPS",
                    "timestamps 参数仅允许 0 / 1 / true / false",
                    int(HTTPStatus.BAD_REQUEST),
                )
            raw_since = (params.get("since", [""])[0] or "").strip()
            since = self.dk_server.backend._validate_log_since(raw_since) if raw_since else None
            self._send_json(
                HTTPStatus.OK,
                self.dk_server.backend.get_container_logs(
                    container_id=cid,
                    tail=tail,
                    timestamps=timestamps,
                    since=since,
                ),
            )
            return
        if sub_path == "/api/containers/config":
            if not self._require_auth(mutate=False):
                return
            cid = params.get("id", [""])[0]
            self._send_json(
                HTTPStatus.OK,
                self.dk_server.backend.get_container_config(container_id=cid),
            )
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
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            try:
                converted = float(val)
            except OverflowError:
                converted = math.inf
            if math.isfinite(converted) and converted >= 0:
                return converted
        raise SecurityBoundaryError("INVALID_FIELD_TYPE", f"字段 {key} 必须为非负数字", int(HTTPStatus.BAD_REQUEST))

    @staticmethod
    def _opt_bool(body: dict[str, Any], key: str, *, default: bool = False) -> bool:
        if key not in body or body[key] is None:
            return default
        val = body[key]
        if not isinstance(val, bool):
            raise SecurityBoundaryError("INVALID_FIELD_TYPE", f"字段 {key} 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
        return val

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        if sub_path == "/api/volumes/create":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"name"})
            self._send_json(HTTPStatus.OK, self.dk_server.backend.create_volume(self._req_str(body, "name")))
            return
        if sub_path == "/api/networks/create":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"name", "driver", "subnet", "gateway", "internal"})
            result = self.dk_server.backend.create_network(
                name=self._req_str(body, "name"), driver=self._req_str(body, "driver", default="bridge"),
                subnet=self._req_str(body, "subnet", default=""), gateway=self._req_str(body, "gateway", default=""),
                internal=self._opt_bool(body, "internal"),
            )
            self._send_json(HTTPStatus.OK, result)
            return
        if sub_path in ("/api/volumes/remove", "/api/networks/remove"):
            if not self._require_auth(mutate=True):
                return
            kind = "volume" if sub_path == "/api/volumes/remove" else "network"
            body = self._read_json_object(max_bytes=4096, allowed_keys={"name"} if kind == "volume" else {"name", "id"})
            if kind == "network" and len(body) != 1:
                raise SecurityBoundaryError("INVALID_NETWORK_TARGET", "请指定网络名称或完整 ID，两者仅选一项", 400)
            field = "id" if "id" in body else "name"
            self._send_json(HTTPStatus.OK, self.dk_server.backend.remove_resource(kind, field, self._req_str(body, field)))
            return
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
            confirm_restart = self._opt_bool(body, "confirmProtectedRestart", default=False)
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

        if sub_path == "/api/containers/resources":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=4096,
                allowed_keys={"id", "cpuLimitCores", "memoryLimitBytes"},
            )
            res = self.dk_server.backend.update_container_resources(
                container_id=self._req_str(body, "id", default=""),
                cpu_limit_cores=body.get("cpuLimitCores"),
                memory_limit_bytes=body.get("memoryLimitBytes"),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/containers/create":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=65536,
                allowed_keys={
                    "name",
                    "image",
                    "ports",
                    "mounts",
                    "env",
                    "network",
                    "restartPolicy",
                    "cpuLimitCores",
                    "memoryLimitBytes",
                    "start",
                    "privileged",
                    "devices",
                    "confirmHostPrivilege",
                },
            )
            try:
                res = self.dk_server.backend.create_standalone_container(
                    name=self._req_str(body, "name", default=""),
                    image=self._req_str(body, "image", default=""),
                    ports=body.get("ports"),
                    mounts=body.get("mounts"),
                    env=body.get("env"),
                    network=self._req_str(body, "network", default="bridge"),
                    restart_policy=self._req_str(body, "restartPolicy", default="unless-stopped"),
                    cpu_limit_cores=body.get("cpuLimitCores"),
                    memory_limit_bytes=body.get("memoryLimitBytes"),
                    start=self._opt_bool(body, "start", default=True),
                    privileged=self._opt_bool(body, "privileged", default=False),
                    devices=body.get("devices"),
                    confirm_host_privilege=self._opt_bool(body, "confirmHostPrivilege", default=False),
                )
            except HostPrivilegeConfirmationRequired as exc:
                self._send_json(exc.status, exc.to_payload())
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/containers/recreate":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=65536,
                allowed_keys={
                    "id",
                    "name",
                    "image",
                    "ports",
                    "mounts",
                    "env",
                    "network",
                    "restartPolicy",
                    "cpuLimitCores",
                    "memoryLimitBytes",
                    "privileged",
                    "devices",
                    "confirmHostPrivilege",
                },
            )
            try:
                res = self.dk_server.backend.recreate_standalone_container(
                    container_id=self._req_str(body, "id", default=""),
                    name=self._req_str(body, "name", default=""),
                    image=self._req_str(body, "image", default=""),
                    ports=body.get("ports"),
                    mounts=body.get("mounts"),
                    env=body.get("env"),
                    network=self._req_str(body, "network", default=""),
                    restart_policy=self._req_str(body, "restartPolicy", default=""),
                    cpu_limit_cores=body.get("cpuLimitCores"),
                    memory_limit_bytes=body.get("memoryLimitBytes"),
                    privileged=self._opt_bool(body, "privileged", default=False),
                    devices=body.get("devices"),
                    confirm_host_privilege=self._opt_bool(body, "confirmHostPrivilege", default=False),
                )
            except HostPrivilegeConfirmationRequired as exc:
                self._send_json(exc.status, exc.to_payload())
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/containers/upgrade":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=4096,
                allowed_keys={"id", "targetImage", "confirmHighRiskUpgrade", "forceRecreate", "waitTimeoutSec"},
            )
            wait_sec = self._opt_nonneg_float(body, "waitTimeoutSec")
            confirm_hr = self._opt_bool(body, "confirmHighRiskUpgrade", default=False)
            force_rec = self._opt_bool(body, "forceRecreate", default=False)
            try:
                status_code, res = self.dk_server.backend.start_container_upgrade_operation(
                    container_id=self._req_str(body, "id", default=""),
                    target_image=self._req_str(body, "targetImage", default=""),
                    confirm_high_risk_upgrade=confirm_hr,
                    force_recreate=force_rec,
                    wait_timeout_sec=wait_sec,
                )
            except ContainerUpgradeConfirmationRequired as exc:
                self._send_json(exc.status, exc.to_payload())
                return
            except OperationConflictError as exc:
                self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "errorCode": exc.code,
                        "error": exc.message,
                        **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                    },
                )
                return
            self._send_json(status_code, res)
            return

        if sub_path == "/api/containers/upgrade/recover":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"transactionId", "action", "confirmedState"})
            res = self.dk_server.backend.recover_container_upgrade(
                transaction_id=self._req_str(body, "transactionId", default=""),
                action=self._req_str(body, "action", default=""),
                confirmed_state=self._req_str(body, "confirmedState", default=""),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/images/pull":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"image", "waitTimeoutSec"})
            wait_sec = self._opt_nonneg_float(body, "waitTimeoutSec")
            try:
                status_code, res = self.dk_server.backend.start_pull_image_operation(
                    image_ref=self._req_str(body, "image", default=""),
                    wait_timeout_sec=wait_sec,
                )
            except OperationConflictError as exc:
                self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "errorCode": exc.code,
                        "error": exc.message,
                        **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                    },
                )
                return
            self._send_json(status_code, res)
            return

        if sub_path == "/api/images/remove":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"image"})
            res = self.dk_server.backend.remove_image(image_ref=self._req_str(body, "image", default=""))
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path in ("/api/host-privilege/request/init", "/api/host-privilege/revoke/init"):
            if not self._require_auth(mutate=True):
                return
            self._read_json_object(max_bytes=1024, allowed_keys=set())
            kind = sub_path.split("/")[-2]
            challenge = self.dk_server.backend.host_privilege.init_challenge(kind)
            self.dk_server.backend.invalidate_overview_cache(include_compose_probe=True)
            self._send_json(HTTPStatus.OK, {"ok": True, "challenge": challenge})
            return

        if sub_path == "/api/host-privilege/pending/cancel":
            if not self._require_auth(mutate=True):
                return
            self._read_json_object(max_bytes=1024, allowed_keys=set())
            status = self.dk_server.backend.host_privilege.cancel_pending()
            self.dk_server.backend.invalidate_overview_cache(include_compose_probe=True)
            self._send_json(HTTPStatus.OK, {"ok": True, "hostPrivilege": status})
            return

        if sub_path in (
            "/api/host-privilege/request", "/api/host-privilege/revoke",
            "/api/host-privilege/request/confirm", "/api/host-privilege/request/cancel",
            "/api/host-privilege/revoke/cancel",
        ):
            if not self._require_auth(mutate=True):
                return
            kind, _, action = sub_path.removeprefix("/api/host-privilege/").partition("/")
            keys = {"challengeId", "nonce", "issuedAtMs"}
            if action == "confirm":
                keys.add("confirmed")
            body = self._read_json_object(max_bytes=1024, allowed_keys=keys)
            result = self.dk_server.backend.host_privilege.respond_to_challenge(kind, action or "submit", body)
            self.dk_server.backend.invalidate_overview_cache(include_compose_probe=True)
            hp_state = result.get("hostPrivilege", {}).get("state") if isinstance(result.get("hostPrivilege"), dict) else None
            _dk_log(logging.INFO, "host_privilege_changed", source="web", action=f"{kind}/{action or 'submit'}", state=hp_state, persist=True)
            self._send_json(HTTPStatus.OK, {"ok": True, **result})
            return

        if sub_path == "/api/compose/up":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={"stackName", "yaml", "env", "waitTimeoutSec", "confirmHostPrivilege"},
            )
            wait_sec = self._opt_nonneg_float(body, "waitTimeoutSec")
            confirm_hp = self._opt_bool(body, "confirmHostPrivilege", default=False)
            raw_env = body.get("env") if "env" in body else None
            try:
                status_code, res = self.dk_server.backend.start_compose_deploy_operation(
                    stack_name=self._req_str(body, "stackName", default=""),
                    yaml_text=self._req_str(body, "yaml", default=""),
                    env_vars=raw_env,
                    confirm_host_privilege=confirm_hp,
                    wait_timeout_sec=wait_sec,
                )
            except HostPrivilegeConfirmationRequired as exc:
                self._send_json(exc.status, exc.to_payload())
                return
            except OperationConflictError as exc:
                self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "errorCode": exc.code,
                        "error": exc.message,
                        **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                    },
                )
                return
            self._send_json(status_code, res)
            return

        if sub_path == "/api/compose/action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=4096,
                allowed_keys={"stackName", "action"},
            )
            res = self.dk_server.backend.compose_stack_action(
                stack_name=self._req_str(body, "stackName", default=""),
                action=self._req_str(body, "action", default=""),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/compose/pull":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=4096,
                allowed_keys={"stackName", "waitTimeoutSec", "confirmHostPrivilege"},
            )
            wait_sec = self._opt_nonneg_float(body, "waitTimeoutSec")
            confirm_hp = self._opt_bool(body, "confirmHostPrivilege", default=False)
            try:
                status_code, res = self.dk_server.backend.start_compose_pull_operation(
                    stack_name=self._req_str(body, "stackName", default=""),
                    confirm_host_privilege=confirm_hp,
                    wait_timeout_sec=wait_sec,
                )
            except HostPrivilegeConfirmationRequired as exc:
                self._send_json(exc.status, exc.to_payload())
                return
            except OperationConflictError as exc:
                self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "errorCode": exc.code,
                        "error": exc.message,
                        **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                    },
                )
                return
            self._send_json(status_code, res)
            return

        if sub_path == "/api/compose/down":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=4096,
                allowed_keys={"stackName", "removeConfig", "waitTimeoutSec"},
            )
            wait_sec = self._opt_nonneg_float(body, "waitTimeoutSec")
            remove_cfg = self._opt_bool(body, "removeConfig", default=False)
            try:
                status_code, res = self.dk_server.backend.start_compose_down_operation(
                    stack_name=self._req_str(body, "stackName", default=""),
                    remove_config=remove_cfg,
                    wait_timeout_sec=wait_sec,
                )
            except OperationConflictError as exc:
                self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "errorCode": exc.code,
                        "error": exc.message,
                        **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                    },
                )
                return
            self._send_json(status_code, res)
            return

        if sub_path == "/api/compose/engine/install":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=8192,
                allowed_keys={
                    "sourceMode",
                    "url",
                    "sha256",
                    "confirmedSha256",
                    "waitTimeoutSec",
                    "confirmHostPrivilege",
                },
            )
            wait_sec = self._opt_nonneg_float(body, "waitTimeoutSec")
            confirm_hp = self._opt_bool(body, "confirmHostPrivilege", default=False)
            try:
                status_code, res = self.dk_server.backend.start_compose_engine_install_operation(
                    source_mode=self._req_str(body, "sourceMode", default="official"),
                    custom_url=self._req_str(body, "url", default=""),
                    expected_sha256=self._req_str(body, "sha256", default=""),
                    confirm_host_privilege=confirm_hp,
                    confirmed_sha256=self._req_str(body, "confirmedSha256", default=""),
                    wait_timeout_sec=wait_sec,
                )
            except HostPrivilegeConfirmationRequired as exc:
                self._send_json(exc.status, exc.to_payload())
                return
            except OperationConflictError as exc:
                self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "errorCode": exc.code,
                        "error": exc.message,
                        **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                    },
                )
                return
            self._send_json(status_code, res)
            return

        if sub_path == "/api/compose/engine/uninstall":
            if not self._require_auth(mutate=True):
                return
            self._read_json_object(max_bytes=1024, allowed_keys=set())
            try:
                res = self.dk_server.backend.uninstall_compose_engine()
            except OperationConflictError as exc:
                self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "errorCode": exc.code,
                        "error": exc.message,
                        **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                    },
                )
                return
            self._send_json(HTTPStatus.OK, res)
            return

        super().handle_api_post(base_prefix, sub_path)


def _run_host_privilege_cli(
    argv: list[str],
    *,
    euid_getter: Callable[[], int] | None = None,
) -> int:
    default_state_dir = Path(
        os.environ.get("STATE_DIR", "").strip() or "/data/backup/plugins/dockerctl/state"
    )
    state_parent = argparse.ArgumentParser(add_help=False)
    state_parent.add_argument("--state-dir", type=Path, default=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(
        prog="dockerctl host-privilege",
        description="Out-of-band root SSH authorization CLI for dockerctl host-privilege mode",
        parents=[state_parent],
    )
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status", parents=[state_parent], help="Show live host-privilege status JSON")
    sub.add_parser("request", parents=[state_parent], help="Request a 10-minute code for SSH approval (root only)")
    p_app = sub.add_parser("approve", parents=[state_parent], help="Approve pending request (root only)")
    p_app.add_argument("--code", required=True, help="Code from the pending web or SSH request")
    p_app.add_argument("--ttl-hours", type=float, default=None, help="Optional expiry hours")
    sub.add_parser("revoke", parents=[state_parent], help="Revoke host-privilege back to DISABLED (root only)")

    args = parser.parse_args(argv)
    state_dir = getattr(args, "state_dir", default_state_dir)
    os.umask(0o077)
    store = HostPrivilegeStore(state_dir, euid_getter=euid_getter)
    try:
        if args.action == "status":
            status = store.get_status()
        elif args.action == "request":
            status = store.request_cli()
        elif args.action == "approve":
            status = store.approve_cli(args.code, ttl_hours=args.ttl_hours)
            _dk_log(logging.INFO, "host_privilege_changed", source="cli", action="approve", state=status.get("state"), persist=True)
        else:
            status = store.revoke_cli()
            _dk_log(logging.INFO, "host_privilege_changed", source="cli", action="revoke", state=status.get("state"), persist=True)
    except SecurityBoundaryError as exc:
        sys.stderr.write(
            json.dumps(
                {"ok": False, "errorCode": exc.code, "error": exc.message},
                ensure_ascii=False,
            )
            + "\n"
        )
        return 1
    sys.stdout.write(
        json.dumps({"ok": True, "hostPrivilege": status}, ensure_ascii=False, indent=2) + "\n"
    )
    return 0


def run_dockerctl_cli(
    argv: list[str] | None = None,
    *,
    _euid_getter: Callable[[], int] | None = None,
) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "host-privilege":
        return _run_host_privilege_cli(raw_argv[1:], euid_getter=_euid_getter)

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
