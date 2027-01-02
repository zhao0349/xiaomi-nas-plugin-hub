"""RP05 boot-time guard against Docker opening empty metadata DBs on `/nas` tmpfs before pool mount."""

from __future__ import annotations

import json
import os
import posixpath
import re
import stat
import subprocess
import time
from pathlib import Path
from typing import Any
from collections.abc import Callable, Mapping

from .registry import atomic_write_json
from shared.plugin_runtime.security import SecurityBoundaryError, read_regular_file_bytes

DOCKER_MOUNT_GUARD_STATE_POSIX = "/run/xiaomi-plugin-hub-docker-mount-guard.json"
DOCKER_DAEMON_JSON_POSIX = "/tmp/dockerd/daemon.json"
DOCKER_DB_BASENAMES = frozenset(
    {
        "metadata.db",
        "metadata_v2.db",
        "containerdmeta.db",
        "snapshots.db",
        "cache.db",
    }
)
_CONTAINER_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_MOUNTINFO_OCTAL_RE = re.compile(r"\\([0-7]{3})")
_POOL_PATH_REDACT_RE = re.compile(r"(/nas/pool\d+)/[^\r\n]*")
_USER_SEG_REDACT_RE = re.compile(r"(/nas/[^/\s]+)/u[0-9A-Za-z_-]+(/[^\r\n]*)?")

MAX_PROC_READ_BYTES = 1024 * 1024
MAX_CONTAINER_DIRS_SCAN = 512
MAX_CONFIG_V2_BYTES = 512 * 1024
MAX_STATE_FILE_BYTES = 16384

CmdRunner = Callable[[list[str], float], tuple[int, str, str]]


def _default_cmd_runner(argv: list[str], timeout_sec: float = 10.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_sec,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout_sec}s"
    except OSError as exc:
        return 126, "", str(exc)


def _default_systemctl_bin() -> str:
    if os.name != "nt" and Path("/usr/bin/systemctl").is_file():
        return "/usr/bin/systemctl"
    return "systemctl"


def _unescape_mountinfo_field(raw: str) -> str:
    return _MOUNTINFO_OCTAL_RE.sub(lambda m: chr(int(m.group(1), 8)), raw)


def parse_mountinfo(text: str) -> dict[int, tuple[str, str]]:
    """Parse `/proc/<pid>/mountinfo` lines into `{mnt_id: (mount_point, fstype)}`."""
    mounts: dict[int, tuple[str, str]] = {}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        left, sep, right = line.partition(" - ")
        if not sep:
            continue
        left_fields = left.split()
        right_fields = right.split()
        if len(left_fields) < 6 or not right_fields:
            continue
        try:
            mnt_id = int(left_fields[0], 10)
        except ValueError:
            continue
        mount_point = posixpath.normpath(_unescape_mountinfo_field(left_fields[4]))
        fstype = _unescape_mountinfo_field(right_fields[0])
        if mount_point and fstype:
            mounts[mnt_id] = (mount_point, fstype)
    return mounts


def resolve_path_mount(
    path_posix: str,
    mountinfo: Mapping[int, tuple[str, str]],
) -> tuple[str, str] | None:
    """Return the deepest matching `(mount_point, fstype)` for a POSIX path."""
    cleaned = _normalize_abs_posix_path(path_posix)
    if cleaned is None:
        return None
    best_len = -1
    best_match: tuple[str, str] | None = None
    for raw_mp, fstype in mountinfo.values():
        mp = posixpath.normpath(raw_mp)
        if mp == "/":
            matched = True
        elif cleaned == mp or cleaned.startswith(mp + "/"):
            matched = True
        else:
            matched = False
        if matched and len(mp) >= best_len:
            best_len = len(mp)
            best_match = (mp, fstype)
    return best_match


def parse_fdinfo_mnt_id(text: str) -> int | None:
    """Extract `mnt_id` integer from `/proc/<pid>/fdinfo/<fd>` text."""
    for line in (text or "").splitlines():
        key, sep, val = line.partition(":")
        if sep and key.strip() == "mnt_id":
            try:
                return int(val.strip(), 0)
            except ValueError:
                return None
    return None


def _normalize_abs_posix_path(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or not cleaned.startswith("/"):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return None
    if ".." in cleaned.split("/"):
        return None
    norm = posixpath.normpath(cleaned)
    return norm if norm.startswith("/") else None


def classify_data_root_scope(data_root: str | None) -> str:
    """Classify effective Docker `data-root` as `builtin`, `nas_pool`, `other`, or `unknown`."""
    norm = _normalize_abs_posix_path(data_root)
    if norm is None:
        return "unknown"
    if norm == "/nas" or norm.startswith("/nas/"):
        return "nas_pool"
    if norm == "/data" or norm.startswith("/data/"):
        return "builtin"
    return "other"


def redact_data_root(data_root: Any) -> str | None:
    """Redact user-identifying `/nas/pool*` segments before persisting or reporting diagnostics."""
    if not isinstance(data_root, str):
        return None
    cleaned = " ".join(data_root.replace("\r", " ").replace("\n", " ").split())
    if not cleaned:
        return None
    cleaned = _POOL_PATH_REDACT_RE.sub(r"\1/[REDACTED_USER_PATH]", cleaned)
    cleaned = _USER_SEG_REDACT_RE.sub(r"\1/[REDACTED_USER_PATH]", cleaned)
    return cleaned[:200]


def _is_isolated_root(root: Path) -> bool:
    if root.is_symlink():
        return True
    try:
        return root.resolve() != Path("/").resolve()
    except OSError:
        return True


def _read_bounded_proc_text(path: Path) -> str | None:
    try:
        if path.is_symlink():
            return None
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            data = fh.read(MAX_PROC_READ_BYTES + 1)
        if len(data) > MAX_PROC_READ_BYTES:
            return None
        return data
    except (FileNotFoundError, PermissionError, OSError):
        return None


def resolve_effective_docker_data_root(
    *,
    root: Path = Path("/"),
    cmd_runner: CmdRunner | None = None,
) -> tuple[str | None, str]:
    """Resolve effective Docker `data-root` from UCI `mi_docker` or `/tmp/dockerd/daemon.json`."""
    runner = cmd_runner or _default_cmd_runner
    if cmd_runner is not None or not _is_isolated_root(root):
        rc, out, _ = runner(["uci", "-q", "get", "mi_docker.globals.data_root"], 5.0)
        if rc == 0:
            candidate = _normalize_abs_posix_path(out)
            if candidate is not None:
                return candidate, "uci"

    daemon_json_path = root / DOCKER_DAEMON_JSON_POSIX.lstrip("/")
    if not daemon_json_path.is_symlink() and daemon_json_path.is_file():
        try:
            raw = read_regular_file_bytes(daemon_json_path, max_bytes=65536).decode("utf-8")
            doc = json.loads(raw)
        except (OSError, SecurityBoundaryError, ValueError, UnicodeDecodeError):
            doc = None
        if isinstance(doc, dict):
            candidate = _normalize_abs_posix_path(doc.get("data-root"))
            if candidate is not None:
                return candidate, "daemon_json"

    return None, "none"


def _is_nas_tmpfs_mount(mount_point: str, fstype: str) -> bool:
    if fstype != "tmpfs":
        return False
    mp = posixpath.normpath(mount_point)
    return mp == "/nas" or mp.startswith("/nas/")


def inspect_dockerd_db_mounts(
    pid: int,
    data_root: str,
    *,
    proc_root: Path = Path("/proc"),
    fd_link_reader: Callable[[Path], str] | None = None,
) -> dict[str, Any]:
    """Inspect open Docker metadata DB fds via `/proc/<pid>/mountinfo` and `fdinfo/*/mnt_id`."""
    pid_mountinfo_text = _read_bounded_proc_text(proc_root / str(pid) / "mountinfo")
    if pid_mountinfo_text is None:
        return {
            "mountinfoReadable": False,
            "mountinfo": {},
            "matchedCount": 0,
            "tmpfsDbNames": [],
            "persistentDbNames": [],
            "unresolvedDbNames": [],
            "allMatchedOnNasTmpfs": False,
        }
    mountinfo = parse_mountinfo(pid_mountinfo_text)
    prefix = data_root.rstrip("/") + "/"
    fd_dir = proc_root / str(pid) / "fd"
    fdinfo_dir = proc_root / str(pid) / "fdinfo"
    read_link = fd_link_reader or (lambda p: os.readlink(p))

    tmpfs_names: set[str] = set()
    persistent_names: set[str] = set()
    unresolved_names: set[str] = set()
    matched_count = 0

    try:
        entries = list(os.scandir(fd_dir))
    except (FileNotFoundError, PermissionError, NotADirectoryError, OSError):
        entries = []

    for entry in entries:
        try:
            target = read_link(Path(entry.path))
        except (FileNotFoundError, PermissionError, OSError):
            continue
        if target.endswith(" (deleted)"):
            target = target[: -len(" (deleted)")]
        norm_target = _normalize_abs_posix_path(target)
        if norm_target is None or not norm_target.startswith(prefix):
            continue
        base_name = posixpath.basename(norm_target)
        if base_name not in DOCKER_DB_BASENAMES:
            continue
        matched_count += 1
        fdinfo_text = _read_bounded_proc_text(fdinfo_dir / entry.name)
        mnt_id = parse_fdinfo_mnt_id(fdinfo_text or "") if fdinfo_text is not None else None
        resolved = mountinfo.get(mnt_id) if mnt_id is not None else None
        if resolved is None:
            unresolved_names.add(base_name)
            continue
        mp, fstype = resolved
        if _is_nas_tmpfs_mount(mp, fstype):
            tmpfs_names.add(base_name)
        else:
            persistent_names.add(base_name)

    return {
        "mountinfoReadable": True,
        "mountinfo": mountinfo,
        "matchedCount": matched_count,
        "tmpfsDbNames": sorted(tmpfs_names),
        "persistentDbNames": sorted(persistent_names),
        "unresolvedDbNames": sorted(unresolved_names),
        "allMatchedOnNasTmpfs": (
            matched_count > 0
            and len(tmpfs_names) > 0
            and not persistent_names
            and not unresolved_names
        ),
    }


def count_valid_pool_containers(containers_dir: Path) -> int:
    """Count container directories under `<data-root>/containers` with matching `config.v2.json` ID."""
    try:
        lst = os.lstat(containers_dir)
    except OSError:
        return 0
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
        return 0

    valid = 0
    scanned = 0
    try:
        with os.scandir(containers_dir) as it:
            for entry in it:
                scanned += 1
                if scanned > MAX_CONTAINER_DIRS_SCAN:
                    break
                if not _CONTAINER_ID_RE.fullmatch(entry.name):
                    continue
                try:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                    cfg_path = Path(entry.path) / "config.v2.json"
                    raw = read_regular_file_bytes(cfg_path, max_bytes=MAX_CONFIG_V2_BYTES).decode("utf-8")
                    doc = json.loads(raw)
                except (
                    FileNotFoundError,
                    NotADirectoryError,
                    PermissionError,
                    OSError,
                    SecurityBoundaryError,
                    ValueError,
                    UnicodeDecodeError,
                ):
                    continue
                if isinstance(doc, dict) and doc.get("ID") == entry.name:
                    valid += 1
    except OSError:
        return valid
    return valid


def _sanitize_state_payload(raw_doc: Mapping[str, Any]) -> dict[str, Any]:
    detail = raw_doc.get("detail")
    sanitized_detail = redact_data_root(detail) if isinstance(detail, str) else None
    data_root_display = redact_data_root(raw_doc.get("dataRootDisplay"))
    return {
        "status": str(raw_doc.get("status") or "unknown")[:64],
        "dataRootScope": str(raw_doc.get("dataRootScope") or "unknown")[:32],
        "dataRootSource": str(raw_doc.get("dataRootSource") or "none")[:32],
        "dataRootDisplay": data_root_display,
        "reportedContainers": (
            raw_doc["reportedContainers"]
            if isinstance(raw_doc.get("reportedContainers"), int) and not isinstance(raw_doc.get("reportedContainers"), bool)
            else None
        ),
        "poolContainerCount": (
            raw_doc["poolContainerCount"]
            if isinstance(raw_doc.get("poolContainerCount"), int) and not isinstance(raw_doc.get("poolContainerCount"), bool)
            else None
        ),
        "tmpfsDbNames": [str(x)[:64] for x in raw_doc.get("tmpfsDbNames", []) if isinstance(x, str)][:16],
        "persistentDbNames": [str(x)[:64] for x in raw_doc.get("persistentDbNames", []) if isinstance(x, str)][:16],
        "restartAttempted": raw_doc.get("restartAttempted") is True,
        "restartSucceeded": (
            raw_doc["restartSucceeded"] if isinstance(raw_doc.get("restartSucceeded"), bool) else None
        ),
        "bridgeNatReplayed": (
            raw_doc["bridgeNatReplayed"] if isinstance(raw_doc.get("bridgeNatReplayed"), bool) else None
        ),
        "checkedAt": (
            int(raw_doc["checkedAt"])
            if isinstance(raw_doc.get("checkedAt"), int) and not isinstance(raw_doc.get("checkedAt"), bool)
            else None
        ),
        "detail": sanitized_detail,
    }


def read_docker_mount_guard_status(root: Path = Path("/")) -> dict[str, Any]:
    """Read-only diagnostics reader for the current boot's Docker mount guard state."""
    state_path = root / DOCKER_MOUNT_GUARD_STATE_POSIX.lstrip("/")
    try:
        if state_path.parent.is_symlink() or state_path.is_symlink():
            return {
                "status": "untrusted_state_file",
                "restartAttempted": False,
                "detail": "Docker 挂载守卫状态路径包含符号链接，已拒绝读取",
            }
        if not state_path.exists():
            return {"status": "not_run", "restartAttempted": False}
        raw = read_regular_file_bytes(state_path, max_bytes=MAX_STATE_FILE_BYTES).decode("utf-8")
        doc = json.loads(raw)
        if not isinstance(doc, dict):
            return {"status": "corrupted", "restartAttempted": False}
    except (OSError, SecurityBoundaryError, ValueError, UnicodeDecodeError) as exc:
        return {
            "status": "corrupted",
            "restartAttempted": False,
            "detail": f"无法读取 Docker 挂载守卫状态: {type(exc).__name__}",
        }
    return _sanitize_state_payload(doc)


def _persist_guard_state(root: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    sanitized = _sanitize_state_payload(payload)
    state_path = root / DOCKER_MOUNT_GUARD_STATE_POSIX.lstrip("/")
    if state_path.parent.is_symlink() or state_path.is_symlink():
        raise OSError("Cannot persist Docker mount guard state to a symlink")
    atomic_write_json(state_path, sanitized, mode=0o600)
    return sanitized


def _parse_main_pid(raw_out: str) -> int | None:
    cleaned = (raw_out or "").strip()
    if not cleaned.isdigit():
        return None
    pid = int(cleaned)
    return pid if pid > 1 else None


def check_and_correct_docker_mount(
    *,
    root: Path = Path("/"),
    docker_bin: str = "/data/docker/docker",
    systemctl_bin: str | None = None,
    bridge_nat_replayer: Callable[[], bool | None] | None = None,
    cmd_runner: CmdRunner | None = None,
    proc_root: Path = Path("/proc"),
    fd_link_reader: Callable[[Path], str] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    wall_clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Probe RP05 Docker `/nas` tmpfs fake-empty-DB state and run at most one `try-restart` per boot."""
    runner = cmd_runner or _default_cmd_runner
    sctl = systemctl_bin or _default_systemctl_bin()
    prior = read_docker_mount_guard_status(root)
    if prior.get("status") in ("corrupted", "untrusted_state_file"):
        # A previous attempt may already have run. Leave Docker and the evidence alone.
        return prior
    prior_restart_attempted = prior.get("restartAttempted") is True
    prior_restart_succeeded = prior.get("restartSucceeded") if prior_restart_attempted else None
    prior_nat_replayed = prior.get("bridgeNatReplayed") if prior_restart_attempted else None
    now_ts = int(wall_clock())

    def _finish(
        status: str,
        *,
        data_root_scope: str = "unknown",
        data_root_source: str = "none",
        data_root_display: str | None = None,
        reported_containers: int | None = None,
        pool_containers: int | None = None,
        tmpfs_dbs: list[str] | None = None,
        persistent_dbs: list[str] | None = None,
        restart_attempted: bool = prior_restart_attempted,
        restart_succeeded: bool | None = prior_restart_succeeded,
        bridge_nat_replayed: bool | None = prior_nat_replayed,
        detail: str | None = None,
    ) -> dict[str, Any]:
        return _persist_guard_state(
            root,
            {
                "status": status,
                "dataRootScope": data_root_scope,
                "dataRootSource": data_root_source,
                "dataRootDisplay": data_root_display,
                "reportedContainers": reported_containers,
                "poolContainerCount": pool_containers,
                "tmpfsDbNames": tmpfs_dbs or [],
                "persistentDbNames": persistent_dbs or [],
                "restartAttempted": restart_attempted,
                "restartSucceeded": restart_succeeded,
                "bridgeNatReplayed": bridge_nat_replayed,
                "checkedAt": now_ts,
                "detail": detail,
            },
        )

    # Condition 1: docker.service must be both active and enabled.
    active_rc, _, _ = runner([sctl, "is-active", "--quiet", "docker.service"], 5.0)
    enabled_rc, _, _ = runner([sctl, "is-enabled", "--quiet", "docker.service"], 5.0)
    if active_rc != 0 or enabled_rc != 0:
        return _finish(
            "skipped_docker_inactive",
            detail="docker.service 未处于 active 且 enabled 状态，跳过挂载守卫",
        )

    # Condition 2: effective data-root must be under `/nas/`.
    data_root, data_root_source = resolve_effective_docker_data_root(root=root, cmd_runner=cmd_runner)
    scope = classify_data_root_scope(data_root)
    display_root = redact_data_root(data_root)
    if scope == "builtin":
        return _finish(
            "skipped_builtin_data_root",
            data_root_scope=scope,
            data_root_source=data_root_source,
            data_root_display=display_root,
            detail="Docker 使用内置 /data 存储，无需 tmpfs 挂载校正",
        )
    if scope != "nas_pool" or data_root is None:
        return _finish(
            "skipped_non_nas_data_root",
            data_root_scope=scope,
            data_root_source=data_root_source,
            data_root_display=display_root,
            detail="Docker data-root 不在 /nas 存储池下，跳过挂载守卫",
        )

    pid_rc, pid_out, _ = runner([sctl, "show", "-p", "MainPID", "--value", "docker.service"], 5.0)
    dockerd_pid = _parse_main_pid(pid_out) if pid_rc == 0 else None
    if dockerd_pid is None:
        return _finish(
            "skipped_unreadable",
            data_root_scope=scope,
            data_root_source=data_root_source,
            data_root_display=display_root,
            detail="未能获取 docker.service MainPID，保持只读跳过",
        )

    # Condition 3: open dockerd metadata DB fds must resolve via mountinfo + mnt_id to `/nas` tmpfs.
    db_probe = inspect_dockerd_db_mounts(
        dockerd_pid,
        data_root,
        proc_root=proc_root,
        fd_link_reader=fd_link_reader,
    )
    if not db_probe["mountinfoReadable"] or db_probe["matchedCount"] == 0:
        return _finish(
            "skipped_unreadable",
            data_root_scope=scope,
            data_root_source=data_root_source,
            data_root_display=display_root,
            detail="未检测到可核验的 dockerd 元数据 DB 描述符，保持只读跳过",
        )
    if db_probe["persistentDbNames"]:
        return _finish(
            "healthy",
            data_root_scope=scope,
            data_root_source=data_root_source,
            data_root_display=display_root,
            tmpfs_dbs=db_probe["tmpfsDbNames"],
            persistent_dbs=db_probe["persistentDbNames"],
            detail="dockerd 元数据 DB 已落在真实存储池文件系统",
        )
    if not db_probe["allMatchedOnNasTmpfs"]:
        return _finish(
            "healthy",
            data_root_scope=scope,
            data_root_source=data_root_source,
            data_root_display=display_root,
            tmpfs_dbs=db_probe["tmpfsDbNames"],
            persistent_dbs=db_probe["persistentDbNames"],
            detail="dockerd 元数据 DB 挂载状态未命中 tmpfs 错位条件",
        )

    # Ensure the real pool filesystem is mounted at `data_root` BEFORE consuming the boot attempt.
    self_mountinfo_text = _read_bounded_proc_text(proc_root / "self" / "mountinfo")
    current_mounts = (
        parse_mountinfo(self_mountinfo_text)
        if self_mountinfo_text is not None
        else db_probe["mountinfo"]
    )
    pool_mount = resolve_path_mount(data_root, current_mounts)
    if pool_mount is None or _is_nas_tmpfs_mount(pool_mount[0], pool_mount[1]):
        return _finish(
            "skipped_pool_unmounted",
            data_root_scope=scope,
            data_root_source=data_root_source,
            data_root_display=display_root,
            tmpfs_dbs=db_probe["tmpfsDbNames"],
            persistent_dbs=db_probe["persistentDbNames"],
            detail="目标存储池尚未挂载完成，等待存储池挂载事件后复检",
        )

    # Condition 4: `docker info` reports 0 containers.
    info_rc, info_out, _ = runner([docker_bin, "info", "--format", "{{.Containers}}"], 10.0)
    info_cleaned = (info_out or "").strip()
    if info_rc != 0 or not info_cleaned.isdigit():
        return _finish(
            "skipped_unreadable",
            data_root_scope=scope,
            data_root_source=data_root_source,
            data_root_display=display_root,
            tmpfs_dbs=db_probe["tmpfsDbNames"],
            detail="docker info 容器计数不可读，保持只读跳过",
        )
    reported_containers = int(info_cleaned)
    if reported_containers > 0:
        return _finish(
            "healthy",
            data_root_scope=scope,
            data_root_source=data_root_source,
            data_root_display=display_root,
            reported_containers=reported_containers,
            tmpfs_dbs=db_probe["tmpfsDbNames"],
            detail="docker info 已报告存在容器，未命中假空库条件",
        )

    # Condition 5: Real mounted pool `<data-root>/containers/` has >= 1 valid container dir.
    data_root_path = root / data_root.lstrip("/")
    if data_root_path.is_symlink():
        return _finish(
            "skipped_unreadable",
            data_root_scope=scope,
            data_root_source=data_root_source,
            data_root_display=display_root,
            reported_containers=reported_containers,
            tmpfs_dbs=db_probe["tmpfsDbNames"],
            detail="Docker data-root 路径为符号链接，已拒绝继续探测",
        )
    containers_dir = data_root_path / "containers"
    pool_containers = count_valid_pool_containers(containers_dir)
    if pool_containers < 1:
        return _finish(
            "healthy",
            data_root_scope=scope,
            data_root_source=data_root_source,
            data_root_display=display_root,
            reported_containers=reported_containers,
            pool_containers=pool_containers,
            tmpfs_dbs=db_probe["tmpfsDbNames"],
            detail="真实存储池 containers 目录无有效存量容器，无需重启 docker.service",
        )

    if prior_restart_attempted:
        return _finish(
            "already_attempted_still_degraded",
            data_root_scope=scope,
            data_root_source=data_root_source,
            data_root_display=display_root,
            reported_containers=reported_containers,
            pool_containers=pool_containers,
            tmpfs_dbs=db_probe["tmpfsDbNames"],
            restart_attempted=True,
            detail="本次开机已执行过一次 docker.service 重启校正，但仍处于 tmpfs 假空库状态，已阻止重复重启",
        )

    # Write-ahead single-boot attempt guard before mutating docker.service.
    _finish(
        "restarting",
        data_root_scope=scope,
        data_root_source=data_root_source,
        data_root_display=display_root,
        reported_containers=reported_containers,
        pool_containers=pool_containers,
        tmpfs_dbs=db_probe["tmpfsDbNames"],
        restart_attempted=True,
        restart_succeeded=None,
        bridge_nat_replayed=None,
        detail="检测到 dockerd 打开了 /nas tmpfs 假空库且存储池存在真实容器，正在执行单次 try-restart",
    )

    restart_rc, _, restart_err = runner([sctl, "try-restart", "docker.service"], 45.0)
    if restart_rc == 0:
        for attempt in range(5):
            active_rc, _, _ = runner([sctl, "is-active", "--quiet", "docker.service"], 5.0)
            if active_rc == 0:
                break
            if attempt < 4:
                sleep_fn(1.0)
        else:
            restart_rc, restart_err = active_rc, "服务在等待期内未进入 active 状态"
    if restart_rc != 0:
        err_note = (restart_err or f"exit {restart_rc}").strip()[:120]
        return _finish(
            "restart_failed",
            data_root_scope=scope,
            data_root_source=data_root_source,
            data_root_display=display_root,
            reported_containers=reported_containers,
            pool_containers=pool_containers,
            tmpfs_dbs=db_probe["tmpfsDbNames"],
            restart_attempted=True,
            restart_succeeded=False,
            bridge_nat_replayed=False,
            detail=f"systemctl try-restart docker.service 失败: {err_note}",
        )

    nat_replayed = True
    if bridge_nat_replayer is not None:
        try:
            nat_replayed = bridge_nat_replayer() is not False
        except Exception:
            nat_replayed = False

    return _finish(
        "restarted_once",
        data_root_scope=scope,
        data_root_source=data_root_source,
        data_root_display=display_root,
        reported_containers=reported_containers,
        pool_containers=pool_containers,
        tmpfs_dbs=db_probe["tmpfsDbNames"],
        restart_attempted=True,
        restart_succeeded=True,
        bridge_nat_replayed=nat_replayed if bridge_nat_replayer is not None else None,
        detail="已执行单次 docker.service 重启校正，避开 /nas tmpfs 假空库启动竞争",
    )
