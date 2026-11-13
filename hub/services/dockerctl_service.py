"""First-party zero-trust backend for Docker Console (`dockerctl`).

Security & Functional Invariants:
- Fixed-argument subprocess execution (`shell=False`), zero `docker exec` exposure.
- Hard protection of `miot_central` against `stop` and `remove` (resolved by both name AND container ID,
  returning `403 PROTECTED_CONTAINER` even inside batch operations).
- Compose YAML & preset deployment security gate: blocks `privileged: true`, host namespace sharing
  (`network_mode: host`, `pid: host`, `ipc: host`, `uts: host`, `userns_mode: host`), dangerous
  capabilities (`SYS_ADMIN`, `ALL`, `SYS_MODULE`, `SYS_PTRACE`), host `devices`, and any host bind
  mount outside `DataPoolSandbox` (`/nas/pool0/<owner>` / `/MiShare/...`).
- Deterministic structured error codes (`PROTECTED_CONTAINER`, `PORT_CONFLICT`, `PULL_TIMEOUT`,
  `IMAGE_NOT_FOUND`, `MOUNT_PERMISSION_DENIED`, `CONTAINER_IN_USE`, `DAEMON_UNAVAILABLE`).
- Persistent pull-time metadata (`pulledAtMs`) supporting `pulled_desc`, `pulled_asc`, `created_desc`.
"""

from __future__ import annotations

import argparse
import datetime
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
from typing import Any, Callable

from ..security import (
    DataPoolSandbox,
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    atomic_write_private_bytes,
    atomic_write_private_json,
    ensure_private_dir,
    read_private_json,
    read_regular_file_bytes,
)


VALID_RESTART_POLICIES = ("no", "always", "unless-stopped", "on-failure")
VALID_IMAGE_SORTS = ("pulled_desc", "pulled_asc", "created_desc")
CONTAINER_ID_OR_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
IMAGE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{1,255}$")
STACK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
NAMED_VOLUME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
DANGEROUS_CAPS = {"ALL", "SYS_ADMIN", "SYS_MODULE", "SYS_PTRACE", "SYS_RAWIO", "DAC_READ_SEARCH"}

CURATED_APP_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "jellyfin",
        "name": "Jellyfin 影音中心",
        "image": "jellyfin/jellyfin:10.9.11",
        "defaultPort": "8096:8096",
        "defaultConfigPath": "/MiShare/Docker/jellyfin/config",
        "defaultMediaPath": "/MiShare/MediaLibrary",
        "summary": "家庭影音硬件解码媒体服务器（数据与配置锚定外挂数据池）",
    },
    {
        "id": "immich-server",
        "name": "Immich 相册管理",
        "image": "ghcr.io/immich-app/immich-server:release",
        "defaultPort": "2283:2283",
        "defaultConfigPath": "/MiShare/Docker/immich/upload",
        "defaultMediaPath": "/MiShare/Photos",
        "summary": "自托管家庭照片与视频时间线备份服务",
    },
    {
        "id": "vaultwarden",
        "name": "Vaultwarden 密码库",
        "image": "vaultwarden/server:1.32.0",
        "defaultPort": "8222:80",
        "defaultConfigPath": "/MiShare/Docker/vaultwarden/data",
        "defaultMediaPath": "",
        "summary": "轻量级自托管 Bitwarden 兼容密码保险箱",
    },
)


def _default_cmd_runner(argv: list[str], timeout_sec: float = 30.0) -> tuple[int, str, str]:
    try:
        res = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
        return res.returncode, res.stdout, res.stderr
    except subprocess.TimeoutExpired as exc:
        raise SecurityBoundaryError(
            "PULL_TIMEOUT",
            "容器引擎或远端镜像仓库响应超时，请检查网络连接后重试",
            int(HTTPStatus.GATEWAY_TIMEOUT),
        ) from exc
    except FileNotFoundError as exc:
        raise SecurityBoundaryError(
            "DAEMON_UNAVAILABLE",
            "未找到宿主机 Docker 客户端二进制或守护进程尚未就绪",
            int(HTTPStatus.SERVICE_UNAVAILABLE),
        ) from exc


def is_protected_container_name(name: str) -> bool:
    return name.strip().lower().lstrip("/") == "miot_central"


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


def audit_and_rewrite_compose_yaml(yaml_text: str, sandbox: DataPoolSandbox) -> str:
    """Audit Compose YAML against container escape vectors and rewrite logical `/MiShare` mounts to host pool paths."""
    if not isinstance(yaml_text, str) or not yaml_text.strip() or len(yaml_text) > 65536:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_YAML",
            "Compose 编排内容为空或超出 64 KiB 上限",
            int(HTTPStatus.BAD_REQUEST),
        )
    if "\x00" in yaml_text:
        raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "Compose 内容包含非法空字节", int(HTTPStatus.BAD_REQUEST))

    rewritten_lines: list[str] = []
    in_volumes_list = False
    volumes_indent = -1
    in_cap_add_list = False
    cap_indent = -1

    for raw_line in yaml_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            rewritten_lines.append(raw_line)
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if in_volumes_list and indent <= volumes_indent and not stripped.startswith("-"):
            in_volumes_list = False
        if in_cap_add_list and indent <= cap_indent and not stripped.startswith("-"):
            in_cap_add_list = False

        low = stripped.lower()
        if re.match(r"^privileged\s*:\s*true\b", low):
            raise SecurityBoundaryError(
                "PRIVILEGED_CONTAINER_DENIED",
                "安全基线禁止部署 privileged: true 特权容器",
            )
        if re.match(r"^(?:network_mode|pid|ipc|uts|userns_mode)\s*:\s*['\"]?host['\"]?\b", low):
            raise SecurityBoundaryError(
                "HOST_NAMESPACE_DENIED",
                "安全基线禁止容器共享宿主机网络/PID/IPC 命名空间",
            )
        if re.match(r"^devices\s*:", low):
            raise SecurityBoundaryError(
                "HOST_DEVICE_DENIED",
                "安全基线禁止直接透传宿主机硬件设备节点 (devices)",
            )
        if "unconfined" in low and ("seccomp" in low or "apparmor" in low):
            raise SecurityBoundaryError(
                "SECURITY_OPT_DOWNGRADE_DENIED",
                "安全基线禁止关闭容器 seccomp 或 apparmor 隔离策略",
            )
        if re.match(r"^container_name\s*:\s*['\"]?/?miot_central['\"]?\s*$", low):
            raise SecurityBoundaryError(
                "PROTECTED_CONTAINER",
                "禁止使用受保护系统核心容器名称 miot_central",
            )

        if re.match(r"^cap_add\s*:", low):
            in_cap_add_list = True
            cap_indent = indent
            inline_caps = re.findall(r"[A-Za-z_]{3,}", stripped.split(":", 1)[1])
            for cap in inline_caps:
                if cap.upper().removeprefix("CAP_") in DANGEROUS_CAPS:
                    raise SecurityBoundaryError(
                        "DANGEROUS_CAPABILITY_DENIED",
                        f"安全基线禁止授予高危内核能力 {cap.upper()}",
                    )
            rewritten_lines.append(raw_line)
            continue

        if in_cap_add_list and stripped.startswith("-"):
            cap_val = stripped.lstrip("-").strip().strip("'\"").upper().removeprefix("CAP_")
            if cap_val in DANGEROUS_CAPS:
                raise SecurityBoundaryError(
                    "DANGEROUS_CAPABILITY_DENIED",
                    f"安全基线禁止授予高危内核能力 {cap_val}",
                )
            rewritten_lines.append(raw_line)
            continue

        if re.match(r"^volumes\s*:", low):
            in_volumes_list = True
            volumes_indent = indent
            rewritten_lines.append(raw_line)
            continue

        if re.match(r"^(?:source|device)\s*:", low):
            key_part, _, val_part = raw_line.partition(":")
            src_raw = val_part.strip().strip("'\"")
            if src_raw.startswith(("/", ".", "~")) or "\\" in src_raw or ":" in src_raw:
                try:
                    _, host_resolved = sandbox.normalize_logical_and_host_path(src_raw)
                except SecurityBoundaryError as exc:
                    raise SecurityBoundaryError(
                        "SYSTEM_MOUNT_DENIED",
                        f"禁止挂载机主外挂数据池之外的宿主机路径: {exc.message}",
                    ) from exc
                host_resolved.mkdir(parents=True, exist_ok=True)
                rewritten_lines.append(f"{key_part}: \"{host_resolved.as_posix()}\"")
                continue

        if in_volumes_list and stripped.startswith("-"):
            item_raw = stripped[1:].strip().strip("'\"")
            if ":" in item_raw:
                parts = item_raw.split(":")
                src_spec = parts[0].strip()
                rest_spec = ":".join(parts[1:])
                if not NAMED_VOLUME_RE.fullmatch(src_spec):
                    try:
                        _, host_resolved = sandbox.normalize_logical_and_host_path(src_spec)
                    except SecurityBoundaryError as exc:
                        raise SecurityBoundaryError(
                            "SYSTEM_MOUNT_DENIED",
                            f"禁止挂载机主外挂数据池之外的宿主机路径: {exc.message}",
                        ) from exc
                    host_resolved.mkdir(parents=True, exist_ok=True)
                    prefix_ws = raw_line[: raw_line.index("-")]
                    rewritten_lines.append(f"{prefix_ws}- \"{host_resolved.as_posix()}:{rest_spec}\"")
                    continue

        rewritten_lines.append(raw_line)

    return "\n".join(rewritten_lines) + "\n"


def _parse_iso_timestamp_ms(raw_ts: str) -> int:
    cleaned = (raw_ts or "").strip()
    if not cleaned:
        return 0
    try:
        # Handle Docker timestamps like "2026-11-02 10:20:30 +0800 CST" or ISO-8601
        iso_part = cleaned.split(" ")[0] + "T" + cleaned.split(" ")[1] if " " in cleaned else cleaned
        iso_part = re.sub(r"(\.[0-9]{6})[0-9]+", r"\1", iso_part.rstrip("Z"))
        dt = datetime.datetime.fromisoformat(iso_part)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0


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
        cmd_runner: Callable[[list[str], float], tuple[int, str, str]] = _default_cmd_runner,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.state_dir = ensure_private_dir(state_dir, mode=0o700)
        self.compose_dir = ensure_private_dir(compose_dir, mode=0o700)
        self.image_meta_file = self.state_dir / "image-metadata.json"
        self.sandbox = DataPoolSandbox(pool_mount=pool_mount, owner_id=owner_id)
        self.docker_bin = docker_bin
        self.cmd_runner = cmd_runner
        self.wall_clock = wall_clock
        self._lock = threading.RLock()
        self._pulled_at_map: dict[str, int] = self._load_image_meta()

    def _load_image_meta(self) -> dict[str, int]:
        loaded = read_private_json(self.image_meta_file, default={})
        if isinstance(loaded, dict):
            return {str(k): int(v) for k, v in loaded.items() if isinstance(k, str) and isinstance(v, int)}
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
        rc_st, out_st, _ = self.cmd_runner(
            [self.docker_bin, "stats", "--no-stream", "--format", "{{json .}}"],
            10.0,
        )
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
            item = json.loads(line)
            cid = str(item.get("ID") or "").strip()
            cname = str(item.get("Names") or "").strip().lstrip("/")
            raw_state = str(item.get("State") or "").strip().lower()
            norm_state = (
                "running"
                if raw_state == "running"
                else ("restarting" if raw_state == "restarting" else "exited")
            )
            cpu_pct, mem_txt = stats_by_name.get(cname, (0.0, "0 B"))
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
                    "protectedSystem": is_protected_container_name(cname),
                }
            )

        if ids_to_inspect:
            rc_ins, out_ins, _ = self.cmd_runner(
                [self.docker_bin, "inspect", "--format", "{{.Id}}|{{.HostConfig.RestartPolicy.Name}}", *ids_to_inspect],
                10.0,
            )
            if rc_ins == 0:
                policy_by_full_id: dict[str, str] = {}
                for ln in out_ins.splitlines():
                    full_id, _, pol = ln.partition("|")
                    pol_clean = pol.strip()
                    if pol_clean in VALID_RESTART_POLICIES:
                        policy_by_full_id[full_id.strip()] = pol_clean
                for entry in raw_containers:
                    full_id = entry.pop("fullId", "")
                    if full_id in policy_by_full_id:
                        entry["restartPolicy"] = policy_by_full_id[full_id]
            else:
                for entry in raw_containers:
                    entry.pop("fullId", None)
        return raw_containers

    def list_images(
        self,
        sort_order: str = "pulled_desc",
        containers_snapshot: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if sort_order not in VALID_IMAGE_SORTS:
            raise SecurityBoundaryError("INVALID_SORT_ORDER", "不支持的镜像排序方式", int(HTTPStatus.BAD_REQUEST))
        containers = self.list_containers() if containers_snapshot is None else containers_snapshot
        used_images = {c["image"] for c in containers}

        rc, out, err = self.cmd_runner([self.docker_bin, "images", "--no-trunc", "--format", "{{json .}}"], 15.0)
        if rc != 0:
            raise classify_docker_cli_error(err, "DAEMON_UNAVAILABLE")

        now_ms = int(self.wall_clock() * 1000)
        images: list[dict[str, Any]] = []
        dirty_meta = False
        with self._lock:
            for line in out.splitlines():
                if not line.strip():
                    continue
                item = json.loads(line)
                img_id = str(item.get("ID") or "").strip()
                repo = str(item.get("Repository") or "<none>").strip()
                tag = str(item.get("Tag") or "latest").strip()
                ref_key = f"{repo}:{tag}"
                created_at_str = str(item.get("CreatedAt") or "")
                created_ms = _parse_iso_timestamp_ms(created_at_str) or now_ms
                if ref_key in self._pulled_at_map:
                    pulled_ms = int(self._pulled_at_map[ref_key])
                    self._pulled_at_map[img_id] = pulled_ms
                    dirty_meta = True
                elif img_id in self._pulled_at_map:
                    pulled_ms = int(self._pulled_at_map[img_id])
                else:
                    pulled_ms = created_ms
                    self._pulled_at_map[img_id] = pulled_ms
                    dirty_meta = True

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
                        "inUse": ref_key in used_images or repo in used_images or img_id in used_images,
                    }
                )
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
            if child.is_dir() and not child.is_symlink():
                yml = child / "compose.yaml"
                if yml.is_file() and not yml.is_symlink():
                    stacks.append({"name": child.name, "updatedAt": int(yml.stat().st_mtime)})
        return stacks

    def get_overview(self, image_sort: str = "pulled_desc") -> dict[str, Any]:
        containers = self.list_containers()
        images = self.list_images(sort_order=image_sort, containers_snapshot=containers)
        stacks = self.list_compose_stacks()
        return {
            "ok": True,
            "containers": containers,
            "images": images,
            "composeStacks": stacks,
            "presets": list(CURATED_APP_PRESETS),
        }

    def _assert_not_protected_target(self, refs: list[str], action: str) -> None:
        if action not in ("stop", "remove"):
            return
        for raw in refs:
            if is_protected_container_name(raw):
                raise SecurityBoundaryError(
                    "PROTECTED_CONTAINER",
                    "系统核心守护容器 miot_central 受保护，禁止停止或删除",
                    int(HTTPStatus.FORBIDDEN),
                )
        # Also resolve container IDs -> real names via live snapshot so ID spoofing cannot stop miot_central!
        containers = self.list_containers()
        for c in containers:
            if c.get("protectedSystem"):
                cid = str(c.get("id") or "")
                cname = str(c.get("name") or "")
                for raw in refs:
                    cleaned = raw.strip().lstrip("/")
                    if cleaned == cname or (cid and (cleaned == cid or cid.startswith(cleaned) or cleaned.startswith(cid))):
                        raise SecurityBoundaryError(
                            "PROTECTED_CONTAINER",
                            "系统核心守护容器 miot_central 受保护，禁止通过容器 ID 停止或删除",
                            int(HTTPStatus.FORBIDDEN),
                        )

    def container_action(self, *, targets: list[str], action: str) -> dict[str, Any]:
        if action not in ("start", "stop", "restart", "remove"):
            raise SecurityBoundaryError("INVALID_ACTION", "不支持的容器生命周期操作", int(HTTPStatus.BAD_REQUEST))
        if not targets or len(targets) > 32:
            raise SecurityBoundaryError("INVALID_TARGETS", "请指定 1 到 32 个目标容器", int(HTTPStatus.BAD_REQUEST))
        cleaned_targets = [self._validate_container_ref(t) for t in targets]
        self._assert_not_protected_target(cleaned_targets, action)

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
        if is_protected_container_name(target) and policy == "no":
            raise SecurityBoundaryError(
                "PROTECTED_CONTAINER",
                "系统核心容器 miot_central 不允许关闭自动重启保护",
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

    def pull_image(self, *, image_ref: str) -> dict[str, Any]:
        cleaned_ref = (image_ref or "").strip()
        if not IMAGE_REF_RE.fullmatch(cleaned_ref) or cleaned_ref.startswith("-"):
            raise SecurityBoundaryError("INVALID_IMAGE_REF", "镜像名称或标签格式非法", int(HTTPStatus.BAD_REQUEST))
        rc, _, err = self.cmd_runner([self.docker_bin, "pull", cleaned_ref], 180.0)
        if rc != 0:
            raise classify_docker_cli_error(err, "PULL_FAILED")
        now_ms = int(self.wall_clock() * 1000)
        norm_ref = cleaned_ref if ":" in cleaned_ref.split("/")[-1] else f"{cleaned_ref}:latest"
        with self._lock:
            self._pulled_at_map[norm_ref] = now_ms
            self._save_image_meta_locked()
        return {"ok": True, "pulledImage": norm_ref, "images": self.list_images("pulled_desc")}

    def remove_image(self, *, image_ref: str) -> dict[str, Any]:
        cleaned_ref = (image_ref or "").strip()
        if not IMAGE_REF_RE.fullmatch(cleaned_ref) or cleaned_ref.startswith("-"):
            raise SecurityBoundaryError("INVALID_IMAGE_REF", "镜像标识格式非法", int(HTTPStatus.BAD_REQUEST))
        rc, _, err = self.cmd_runner([self.docker_bin, "rmi", cleaned_ref], 30.0)
        if rc != 0:
            raise classify_docker_cli_error(err)
        return {"ok": True, "removedImage": cleaned_ref, "images": self.list_images("pulled_desc")}

    def deploy_compose_stack(self, *, stack_name: str, yaml_text: str) -> dict[str, Any]:
        cleaned_stack = (stack_name or "").strip().lower()
        if not STACK_NAME_RE.fullmatch(cleaned_stack):
            raise SecurityBoundaryError(
                "INVALID_STACK_NAME",
                "Compose 编排栈名称仅允许小写字母、数字、连字符和下划线（2~64 字符）",
                int(HTTPStatus.BAD_REQUEST),
            )
        safe_yaml = audit_and_rewrite_compose_yaml(yaml_text, self.sandbox)
        stack_dir = ensure_private_dir(self.compose_dir / cleaned_stack, mode=0o700)
        compose_file = stack_dir / "compose.yaml"
        atomic_write_private_bytes(compose_file, safe_yaml.encode("utf-8"), mode=0o600)

        rc, _, err = self.cmd_runner(
            [self.docker_bin, "compose", "-f", str(compose_file), "-p", cleaned_stack, "up", "-d"],
            180.0,
        )
        if rc != 0:
            raise classify_docker_cli_error(err, "COMPOSE_DEPLOY_FAILED")
        return {"ok": True, "stackName": cleaned_stack, "composeStacks": self.list_compose_stacks()}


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
            socket_group=socket_group,
            require_account_header=require_account_header,
            health_only=health_only,
            health_paths=("/healthz", "/api/health"),
            default_dedicated_socket=default_dedicated_socket,
        )


class DockerCtlRequestHandler(ZeroTrustPluginRequestHandler):
    max_json_body_bytes = 128 * 1024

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
            self._send_json(HTTPStatus.OK, {"ok": True, "presets": list(CURATED_APP_PRESETS)})
            return
        if sub_path == "/api/containers/logs":
            if not self._require_auth(mutate=False):
                return
            cid = params.get("id", [""])[0]
            tail = int(params.get("tail", ["200"])[0] or "200")
            self._send_json(HTTPStatus.OK, self.dk_server.backend.get_container_logs(container_id=cid, tail=tail))
            return
        super().handle_api_get(base_prefix, sub_path, query)

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        if sub_path == "/api/containers/action":
            if not self._require_auth(mutate=True, risk_weight=5, destructive=True):
                return
            body = self._read_json_object(max_bytes=8192, allowed_keys={"id", "ids", "action"})
            raw_targets: list[str] = []
            if isinstance(body.get("id"), str):
                raw_targets.append(body["id"])
            if isinstance(body.get("ids"), list):
                raw_targets.extend(str(x) for x in body["ids"])
            res = self.dk_server.backend.container_action(
                targets=raw_targets,
                action=str(body.get("action", "")),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/containers/restart-policy":
            if not self._require_auth(mutate=True, risk_weight=3):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"id", "restartPolicy"})
            res = self.dk_server.backend.update_restart_policy(
                container_id=str(body.get("id", "")),
                policy=str(body.get("restartPolicy", "")),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/images/pull":
            if not self._require_auth(mutate=True, risk_weight=3):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"image"})
            res = self.dk_server.backend.pull_image(image_ref=str(body.get("image", "")))
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/images/remove":
            if not self._require_auth(mutate=True, risk_weight=5, destructive=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"image"})
            res = self.dk_server.backend.remove_image(image_ref=str(body.get("image", "")))
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/compose/up":
            if not self._require_auth(mutate=True, risk_weight=6, destructive=True):
                return
            body = self._read_json_object(allowed_keys={"stackName", "yaml"})
            res = self.dk_server.backend.deploy_compose_stack(
                stack_name=str(body.get("stackName", "")),
                yaml_text=str(body.get("yaml", "")),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        super().handle_api_post(base_prefix, sub_path)


def run_dockerctl_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xiaomi NAS First-Party Docker Console")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PLUG_PORT", "9302")))
    parser.add_argument("--unix-socket", default=os.environ.get("UNIX_SOCKET", "/run/xiaomi-dockerctl/http.sock"))
    parser.add_argument("--socket-group", default=os.environ.get("SOCKET_GROUP", "www-data"))
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ.get("STATE_DIR", "/data/backup/plugins/dockerctl/state")),
    )
    parser.add_argument(
        "--compose-dir",
        type=Path,
        default=Path(os.environ.get("COMPOSE_DIR", "/data/backup/plugins/dockerctl/compose")),
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path(os.environ.get("STATIC_DIR", "/data/plugin/dockerctl/current/ui")),
    )
    parser.add_argument("--pool-mount", type=Path, default=Path(os.environ.get("POOL_MOUNT", "/nas/pool0")))
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "u10001"))
    parser.add_argument("--docker-bin", default=os.environ.get("DOCKER_BIN", "/data/docker/docker"))
    parser.add_argument("--native-access-file", type=Path, default=os.environ.get("NATIVE_ACCESS_FILE"))
    parser.add_argument("--dev", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o077)

    admin_users = None
    if args.native_access_file:
        access = json.loads(read_regular_file_bytes(Path(args.native_access_file), max_bytes=65536).decode("utf-8"))
        if access.get("user_id") != args.user_id or not access.get("allowed_users"):
            raise SystemExit("Native access configuration does not match service owner")
        admin_users = set(access["allowed_users"])

    backend = DockerCtlBackend(
        state_dir=args.state_dir,
        compose_dir=args.compose_dir,
        pool_mount=args.pool_mount,
        owner_id=args.user_id,
        docker_bin=args.docker_bin,
    )

    if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
        unix_srv = DockerCtlHTTPServer(
            args.unix_socket,
            backend=backend,
            ui_dir=args.ui_dir,
            user_id=args.user_id,
            admin_users=admin_users,
            dev=False,
            trusted_proxy=True,
            socket_group=args.socket_group,
            require_account_header=bool(args.native_access_file),
        )
        health_srv = DockerCtlHTTPServer(
            (args.host, args.port),
            backend=backend,
            ui_dir=args.ui_dir,
            user_id=args.user_id,
            dev=False,
            trusted_proxy=False,
            health_only=True,
        )
        t = threading.Thread(target=health_srv.serve_forever, name="dockerctl-health", daemon=True)
        t.start()
        try:
            unix_srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            unix_srv.server_close()
            health_srv.shutdown()
            health_srv.server_close()
        return 0

    srv = DockerCtlHTTPServer(
        (args.host, args.port),
        backend=backend,
        ui_dir=args.ui_dir,
        user_id=args.user_id,
        admin_users=admin_users,
        dev=args.dev,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0
