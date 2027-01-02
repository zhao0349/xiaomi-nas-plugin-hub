"""Docker container listing, lifecycle actions, logs, and storage topology."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from .compose_installer import SHA256_HEX_RE
from .upgrade_engine import BACKUP_NAME_MARKER

import datetime
import ipaddress
import json
import re
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from hub.security import SecurityBoundaryError

from .cli_errors import (
    CONTAINER_ID_OR_NAME_RE,
    NAMED_VOLUME_RE,
    SYSTEM_NETWORK_NAMES,
    VALID_RESTART_POLICIES,
    _CONTAINER_INSPECT_FORMAT,
    _ContainerInspectResult,
    _dk_log,
    _parse_docker_names,
    classify_docker_cli_error,
    is_protected_container_name,
)

if TYPE_CHECKING:
    from .backend import DockerCtlBackend


class DockerContainerService:
    """Manage Docker containers, logs, volumes, and networks."""

    _LOG_SINCE_UNIX_RE = re.compile(r"^\d{1,12}(?:\.\d{1,9})?$")
    _LOG_SINCE_ISO_RE = re.compile(
        r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})?$"
    )
    _LOG_SINCE_DURATION_RE = re.compile(r"^(?:\d+(?:ms|s|m|h))+$")

    def __init__(self, backend: DockerCtlBackend) -> None:
        self._backend = backend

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
        rc, out, err = self._backend.cmd_runner([self._backend.docker_bin, "ps", "-a", "--no-trunc", "--format", "{{json .}}"], 15.0)
        if rc != 0:
            raise classify_docker_cli_error(err, "DAEMON_UNAVAILABLE")
        try:
            return [json.loads(line) for line in out.splitlines() if line.strip()]
        except ValueError as exc:
            raise SecurityBoundaryError("DAEMON_UNAVAILABLE", "Docker 守护进程返回了无效的容器列表数据", 502) from exc

    def _fetch_container_stats(self) -> dict[str, tuple[float, str]]:
        stats_by_name: dict[str, tuple[float, str]] = {}
        try:
            rc_st, out_st, _ = self._backend.cmd_runner(
                [self._backend.docker_bin, "stats", "--no-stream", "--format", "{{json .}}"],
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
            rc_ins, raw, err_ins = self._backend.cmd_runner(
                [
                    self._backend.docker_bin,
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
                    entry["composeProject"] = compose_proj
                    entry["managedByHub"] = managed
        for entry in raw_containers:
            entry.pop("fullId", None)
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

    def _resource_cli(self, *args: str) -> str:
        rc, out, err = self._backend.cmd_runner([self._backend.docker_bin, *args], 15.0)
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
        with self._backend._lock:
            try:
                if name in self._resource_cli("volume", "ls", "-q").splitlines():
                    raise SecurityBoundaryError("VOLUME_ALREADY_EXISTS", "同名存储卷已存在", 409)
                self._resource_cli("volume", "create", "--", name)
                volumes = self.list_storage_topology("volume")["volumes"]
            finally:
                self._backend.invalidate_overview_cache()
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
        with self._backend._lock:
            try:
                if name in self._resource_cli("network", "ls", "--format", "{{.Name}}").splitlines():
                    raise SecurityBoundaryError("NETWORK_ALREADY_EXISTS", "同名网络已存在", 409)
                nid = self._resource_cli(*args, "--", name).strip()
                networks = self.list_storage_topology("network")["networks"]
            finally:
                self._backend.invalidate_overview_cache()
        return {"ok": True, "network": next(n for n in networks if n["id"] == nid), "networks": networks}

    def remove_resource(self, kind: str, field: str, target: str) -> dict[str, Any]:
        if field == "id":
            if not SHA256_HEX_RE.fullmatch(target):
                raise SecurityBoundaryError("INVALID_NETWORK_ID", "请使用清单中完整的网络 ID", 400)
        elif not NAMED_VOLUME_RE.fullmatch(target):
            raise SecurityBoundaryError(f"INVALID_{kind.upper()}_NAME", "资源名称格式无效", 400)
        key = kind + "s"
        with self._backend._lock:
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
                self._backend.invalidate_overview_cache()
        return {"ok": True, "removed": target, key: remaining}

    def _targets_include_protected_container(self, refs: list[str]) -> bool:
        for raw in refs:
            if is_protected_container_name(raw):
                return True
        rc, out, err = self._backend.cmd_runner(
            [self._backend.docker_bin, "ps", "-a", "--no-trunc", "--format", "{{json .}}"],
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
        for tx in self._backend._upgrade_service._load_all_container_upgrade_txs():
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
            rc, _, err = self._backend.cmd_runner([self._backend.docker_bin, docker_verb, *cleaned_targets], 30.0)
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
            self._backend.invalidate_overview_cache()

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
            rc, _, err = self._backend.cmd_runner([self._backend.docker_bin, "update", f"--restart={policy}", target], 15.0)
            if rc != 0:
                raise classify_docker_cli_error(err)
            return {"ok": True, "containerId": target, "restartPolicy": policy}
        finally:
            self._backend.invalidate_overview_cache()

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
        cmd = [self._backend.docker_bin, "logs", "--tail", str(bounded_tail)]
        if timestamps:
            cmd.append("--timestamps")
        if cleaned_since is not None:
            cmd.extend(["--since", cleaned_since])
        cmd.append(target)
        fetched_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rc, out, err = self._backend.cmd_runner(cmd, 10.0)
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
