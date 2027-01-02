"""Docker CLI helpers, error classification, and host-privilege store."""

from __future__ import annotations

from collections.abc import Mapping
from hub import log_utils as _dk_log_utils

import copy
import logging
import os
import re
import subprocess
import threading
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

from hub.root_approval import PENDING_TTL_SEC, RootApprovalStore
from hub.security import SecurityBoundaryError

logger = logging.getLogger("xiaomi_nas_plugin_hub.dockerctl")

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
