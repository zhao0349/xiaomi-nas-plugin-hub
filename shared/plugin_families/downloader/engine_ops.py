"""Managed Docker engine operation tracking and preflight status probes."""

from __future__ import annotations

import copy
import json
import re
import secrets
import threading
from collections.abc import Callable
from http import HTTPStatus
from typing import Any

from shared.plugin_runtime.download_labels import (
    MANAGED_CONTAINER_LABEL_KEY,
    MANAGED_PROVIDER_LABEL_KEY,
)
from shared.plugin_runtime.operations import (
    ACTIVE_OP_STATUSES,
    build_operation_public_view,
    save_operation_state_snapshot,
)
from shared.plugin_runtime.security_io import SecurityBoundaryError, read_private_json

from .driver_protocol import get_download_engine_spec
from .validation import (
    ENGINE_OP_ID_RE,
    MANAGED_IDLE_IO_LABEL_KEY,
    MANAGED_IDLE_IO_PROFILE_VERSION,
    MAX_RETAINED_ENGINE_OPERATIONS,
    MIN_DATA_PARTITION_FREE_BYTES,
    _parse_forward_policy,
    _parse_masquerade_rule_active,
    validate_rfc1918_bridge_cidr,
)


class DownloadEngineOpsMixin:
    """Engine operation ledger, disk/container/NAT probes, and status reporting."""

    def _engine_spec(self) -> dict[str, Any]:
        if self._engine_spec_override is not None:
            return self._engine_spec_override
        return get_download_engine_spec(self.provider_id)

    @staticmethod
    def _public_engine_op_view(
        op: dict[str, Any],
        *,
        include_result: bool = True,
        include_ok: bool = True,
    ) -> dict[str, Any]:
        view = build_operation_public_view(op, include_result=include_result)
        view["createdAtMs"] = view["startedAtMs"]
        if include_ok:
            view["ok"] = True
        return view

    def _persist_engine_operations_locked(self) -> None:
        try:
            save_operation_state_snapshot(
                self.operations_state_file,
                [
                    self._engine_operations[oid]
                    for oid in self._engine_op_order
                    if oid in self._engine_operations
                ],
                max_records=MAX_RETAINED_ENGINE_OPERATIONS,
            )
        except OSError:
            pass

    def _update_engine_operation_progress(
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
        with self._engine_ops_lock:
            op = self._engine_operations.get(op_id)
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
            view = self._public_engine_op_view(op, include_result=False, include_ok=False)
            self._report_engine_op_notification(view)

    def _find_active_engine_operation(
        self,
        *,
        exclude_op_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self._engine_ops_lock:
            for oid in reversed(self._engine_op_order):
                if exclude_op_id and oid == exclude_op_id:
                    continue
                op = self._engine_operations.get(oid)
                if op is not None and op["status"] in ACTIVE_OP_STATUSES:
                    return self._public_engine_op_view(op, include_result=False, include_ok=False)
        return None

    def _create_engine_operation(self, *, kind: str, target: str) -> tuple[str, threading.Event]:
        op_id = f"dl-op-{secrets.token_hex(6)}"
        now_ms = int(self.wall_clock() * 1000)
        ev = threading.Event()
        engine_label = "qBittorrent" if self.provider_id == "qbittorrent" else "Motrix"
        with self._engine_ops_lock:
            self._engine_operations[op_id] = {
                "operationId": op_id,
                "kind": kind,
                "target": target,
                "resourceKey": f"download:{self.provider_id}:engine",
                "title": f"部署受管 {engine_label} 引擎",
                "status": "running",
                "stage": "校验 /data 空间与数据池",
                "progressMode": "indeterminate",
                "percent": None,
                "detail": f"目标镜像：{target}",
                "createdAtMs": now_ms,
                "startedAtMs": now_ms,
                "updatedAtMs": now_ms,
                "finishedAtMs": None,
                "result": None,
                "error": "",
                "errorMessage": "",
                "errorCode": "",
            }
            self._engine_op_order.append(op_id)
            self._engine_op_events[op_id] = ev
            while len(self._engine_op_order) > MAX_RETAINED_ENGINE_OPERATIONS:
                oldest = self._engine_op_order.pop(0)
                self._engine_operations.pop(oldest, None)
                self._engine_op_events.pop(oldest, None)
            self._persist_engine_operations_locked()
            view = self._public_engine_op_view(
                self._engine_operations[op_id],
                include_result=False,
                include_ok=False,
            )
            self._report_engine_op_notification(view)
        return op_id, ev

    def _finish_engine_operation_success(self, op_id: str, result: dict[str, Any]) -> None:
        now_ms = int(self.wall_clock() * 1000)
        view: dict[str, Any] | None = None
        with self._engine_ops_lock:
            op = self._engine_operations.get(op_id)
            if op is not None:
                op["status"] = "succeeded"
                op["stage"] = "已完成"
                if op.get("progressMode") == "determinate":
                    op["percent"] = 100.0
                op["updatedAtMs"] = now_ms
                op["finishedAtMs"] = now_ms
                op["result"] = copy.deepcopy(result)
                self._persist_engine_operations_locked()
                view = self._public_engine_op_view(op, include_result=False, include_ok=False)
                self._report_engine_op_notification(view)
            ev = self._engine_op_events.get(op_id)
        if ev is not None:
            ev.set()

    def _finish_engine_operation_error(self, op_id: str, exc: Exception) -> None:
        code = exc.code if isinstance(exc, SecurityBoundaryError) else "ENGINE_OPERATION_FAILED"
        msg = exc.message if isinstance(exc, SecurityBoundaryError) else str(exc)
        status = exc.status if isinstance(exc, SecurityBoundaryError) else int(HTTPStatus.INTERNAL_SERVER_ERROR)
        now_ms = int(self.wall_clock() * 1000)
        view: dict[str, Any] | None = None
        with self._engine_ops_lock:
            op = self._engine_operations.get(op_id)
            if op is not None:
                op["status"] = "failed"
                op["stage"] = "执行失败"
                op["progressMode"] = "indeterminate"
                op["percent"] = None
                op["updatedAtMs"] = now_ms
                op["finishedAtMs"] = now_ms
                op["error"] = msg
                op["errorMessage"] = msg
                op["errorCode"] = code
                op["errorStatus"] = status
                op["httpStatus"] = status
                self._persist_engine_operations_locked()
                view = self._public_engine_op_view(op, include_result=False, include_ok=False)
                self._report_engine_op_notification(view)
            ev = self._engine_op_events.get(op_id)
        if ev is not None:
            ev.set()

    def get_engine_operation(self, operation_id: str) -> dict[str, Any]:
        cleaned = (operation_id or "").strip()
        if not ENGINE_OP_ID_RE.fullmatch(cleaned):
            raise SecurityBoundaryError(
                "INVALID_OPERATION_ID",
                "下载引擎操作 ID 格式非法",
                int(HTTPStatus.BAD_REQUEST),
            )
        with self._engine_ops_lock:
            op = self._engine_operations.get(cleaned)
            if op is None:
                raise SecurityBoundaryError(
                    "OPERATION_NOT_FOUND",
                    f"未找到下载引擎操作记录: {cleaned}",
                    int(HTTPStatus.NOT_FOUND),
                )
            return self._public_engine_op_view(op, include_result=True, include_ok=True)

    def list_engine_operations(self) -> list[dict[str, Any]]:
        with self._engine_ops_lock:
            return [
                self._public_engine_op_view(self._engine_operations[oid], include_result=False, include_ok=True)
                for oid in reversed(self._engine_op_order)
                if oid in self._engine_operations
            ]

    def _run_tracked_engine_operation(
        self,
        *,
        kind: str,
        target: str,
        runner_fn: Callable[[str], dict[str, Any]],
        wait_timeout_sec: float | None = None,
        on_finally: Callable[[], None] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        worker_started = False
        try:
            op_id, done_event = self._create_engine_operation(kind=kind, target=target)
            err_box: list[Exception] = []
            res_box: list[dict[str, Any]] = []

            def _worker() -> None:
                try:
                    res = runner_fn(op_id)
                    res_box.append(res)
                    self._finish_engine_operation_success(op_id, res)
                except Exception as exc:
                    err_box.append(exc)
                    self._finish_engine_operation_error(op_id, exc)
                finally:
                    with self._engine_ops_lock:
                        self._engine_op_threads.discard(threading.current_thread())
                    if on_finally is not None:
                        on_finally()

            worker = threading.Thread(
                target=_worker,
                name=f"{self.provider_id}-{kind}-{op_id[-6:]}",
                daemon=True,
            )
            with self._engine_ops_lock:
                self._engine_op_threads.add(worker)
            try:
                worker.start()
                worker_started = True
            except Exception as exc:
                with self._engine_ops_lock:
                    self._engine_op_threads.discard(worker)
                self._finish_engine_operation_error(op_id, exc)
                raise
        except Exception:
            if not worker_started and on_finally is not None:
                on_finally()
            raise

        effective_wait = (
            self.http_long_op_wait_sec
            if wait_timeout_sec is None
            else min(30.0, max(0.0, float(wait_timeout_sec)))
        )
        if effective_wait > 0:
            done_event.wait(timeout=effective_wait)
        if done_event.is_set():
            if err_box:
                raise err_box[0]
            if res_box:
                return int(HTTPStatus.OK), res_box[0]
        with self._engine_ops_lock:
            op = self._engine_operations.get(op_id)
            accepted_view = (
                self._public_engine_op_view(op, include_result=False, include_ok=False)
                if op is not None
                else {"operationId": op_id, "operationStatus": "running", "kind": kind, "target": target}
            )
        return int(HTTPStatus.ACCEPTED), {"ok": True, "accepted": True, **accepted_view}

    def _probe_data_partition_space(self) -> dict[str, Any]:
        probe_path = self.data_partition_probe_path
        try:
            usage = self.disk_usage_fn(probe_path)
            free_bytes = max(0, int(usage.free))
            total_bytes = max(0, int(usage.total))
            return {
                "probePath": str(probe_path),
                "freeBytes": free_bytes,
                "totalBytes": total_bytes,
                "freeMiB": free_bytes // (1024 * 1024),
                "minRequiredMiB": MIN_DATA_PARTITION_FREE_BYTES // (1024 * 1024),
                "sufficient": free_bytes >= MIN_DATA_PARTITION_FREE_BYTES,
                "available": True,
            }
        except OSError as exc:
            return {
                "probePath": str(probe_path),
                "freeBytes": 0,
                "totalBytes": 0,
                "freeMiB": 0,
                "minRequiredMiB": MIN_DATA_PARTITION_FREE_BYTES // (1024 * 1024),
                "sufficient": False,
                "available": False,
                "error": str(exc),
            }

    def _inspect_managed_container(self, ref: str | None = None) -> dict[str, Any]:
        spec = self._engine_spec()
        cname = ref or str(spec["containerName"])
        rc, out, err = self.cmd_runner([self.docker_bin, "inspect", cname], 10.0)
        if rc != 0:
            return {
                "exists": False,
                "running": False,
                "status": "not_installed",
                "image": "",
                "ownershipVerified": False,
                "labels": {},
                "tmpfsMounts": {},
                "inspectError": (err or "").strip()[:200],
            }
        try:
            parsed = json.loads(out)
            entry = parsed[0] if isinstance(parsed, list) and parsed else (parsed if isinstance(parsed, dict) else {})
        except ValueError:
            entry = {}
        state_obj = entry.get("State") if isinstance(entry.get("State"), dict) else {}
        cfg_obj = entry.get("Config") if isinstance(entry.get("Config"), dict) else {}
        host_cfg = entry.get("HostConfig") if isinstance(entry.get("HostConfig"), dict) else {}
        tmpfs_raw = host_cfg.get("Tmpfs")
        tmpfs_mounts = (
            {str(k): str(v) for k, v in tmpfs_raw.items()}
            if isinstance(tmpfs_raw, dict)
            else {}
        )
        labels = cfg_obj.get("Labels") if isinstance(cfg_obj.get("Labels"), dict) else {}
        owned = (
            str(labels.get(MANAGED_CONTAINER_LABEL_KEY, "")).strip().lower() == "true"
            and str(labels.get(MANAGED_PROVIDER_LABEL_KEY, "")).strip() == self.provider_id
        )
        running = state_obj.get("Running") is True
        raw_status = str(state_obj.get("Status") or "unknown").strip().lower()
        # Docker's Running flag stays true while paused or restarting. Expose
        # the specific state even if the status string still says "running".
        for flag in ("Dead", "Restarting", "Paused"):
            if state_obj.get(flag):
                raw_status = flag.lower()
                break
        if not isinstance(state_obj.get("Running"), bool):
            raw_status = "unknown"
        return {
            "exists": True,
            "id": str(entry.get("Id") or ""),
            "name": str(entry.get("Name") or "").lstrip("/"),
            "running": running,
            "status": raw_status if owned else "external_conflict",
            "image": str(cfg_obj.get("Image") or ""),
            "ownershipVerified": owned,
            "labels": {str(k): str(v) for k, v in labels.items()},
            "tmpfsMounts": tmpfs_mounts,
            "inspectError": "",
        }

    def _detect_docker0_cidr(self) -> str | None:
        # Primary: /usr/sbin/ip -4 -o addr show dev docker0
        rc, out, _ = self.cmd_runner([self.ip_bin, "-4", "-o", "addr", "show", "dev", "docker0"], 8.0)
        if rc == 0 and out:
            match = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+/\d+)", out)
            if match:
                try:
                    return validate_rfc1918_bridge_cidr(match.group(1))
                except SecurityBoundaryError:
                    pass
        # Fallback: /data/docker/docker network inspect bridge
        rc2, out2, _ = self.cmd_runner(
            [self.docker_bin, "network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Subnet}}"],
            8.0,
        )
        if rc2 == 0 and out2.strip():
            first_line = out2.strip().splitlines()[0].strip()
            try:
                return validate_rfc1918_bridge_cidr(first_line)
            except SecurityBoundaryError:
                pass
        return None

    def _read_nat_persisted_state(self) -> dict[str, Any] | None:
        try:
            if self.nat_state_file.is_symlink() or not self.nat_state_file.is_file():
                return None
            raw = read_private_json(self.nat_state_file)
            return raw if isinstance(raw, dict) else None
        except (OSError, SecurityBoundaryError):
            return None

    def probe_bridge_nat_preflight(self) -> dict[str, Any]:
        daemon_iptables_false: bool | None = None
        try:
            if self.docker_daemon_json.is_file() and not self.docker_daemon_json.is_symlink():
                daemon_doc = json.loads(self.docker_daemon_json.read_text(encoding="utf-8"))
                if isinstance(daemon_doc, dict) and "iptables" in daemon_doc:
                    daemon_iptables_false = daemon_doc.get("iptables") is False
        except (OSError, ValueError):
            daemon_iptables_false = None

        ip_forward_enabled: bool | None = None
        try:
            if self.ip_forward_file.is_file() and not self.ip_forward_file.is_symlink():
                ip_forward_enabled = self.ip_forward_file.read_text(encoding="utf-8").strip() == "1"
        except OSError:
            ip_forward_enabled = None

        docker0_cidr = self._detect_docker0_cidr()
        nat_rc, nat_out, _ = self.cmd_runner([self.iptables_bin, "-t", "nat", "-S", "POSTROUTING"], 8.0)
        masquerade_active = (
            _parse_masquerade_rule_active(nat_out, docker0_cidr)
            if (nat_rc == 0 and docker0_cidr)
            else False
        )
        fwd_rc, fwd_out, _ = self.cmd_runner([self.iptables_bin, "-S", "FORWARD"], 8.0)
        forward_policy = _parse_forward_policy(fwd_out) if fwd_rc == 0 else "unknown"
        persisted = self._read_nat_persisted_state()
        persisted_enabled = bool(persisted and persisted.get("enabled") is True)
        nat_needed = bool(daemon_iptables_false is True and not masquerade_active)
        return {
            "daemonIptablesFalse": daemon_iptables_false,
            "ipForwardEnabled": ip_forward_enabled,
            "docker0Cidr": docker0_cidr or "",
            "masqueradeRuleActive": masquerade_active,
            "forwardPolicy": forward_policy,
            "persistedEnabled": persisted_enabled,
            "natNeeded": nat_needed,
            "stateFilePath": str(self.nat_state_file),
        }

    def update_readiness(self) -> tuple[bool, str]:
        if self._find_active_engine_operation() is not None:
            return True, "正在部署或更新下载引擎"
        return False, ""

    def _probe_idle_io_hardening(self, *, container: dict[str, Any]) -> dict[str, Any]:
        """Read-only probe indicating whether idle HDD wake-up / eMMC flash wear hardening is active."""
        owned_exists = bool(container["exists"] and container["ownershipVerified"])
        labels = container.get("labels") if isinstance(container.get("labels"), dict) else {}
        label_ok = labels.get(MANAGED_IDLE_IO_LABEL_KEY) == MANAGED_IDLE_IO_PROFILE_VERSION
        spec = self._engine_spec()
        probe_fn = spec.get("probeIdleIoHardening")
        if callable(probe_fn):
            return probe_fn(
                engine_config_dir=self.engine_config_dir,
                container=container,
                owned_exists=owned_exists,
                label_ok=label_ok,
            )
        return {
            "profileVersion": MANAGED_IDLE_IO_PROFILE_VERSION,
            "applied": bool(owned_exists and label_ok),
            "needsRedeploy": bool(owned_exists and not label_ok),
            "configSynced": bool(label_ok),
            "containerHardened": bool(label_ok),
            "summary": "",
        }

    def get_managed_engine_status(self) -> dict[str, Any]:
        spec = self._engine_spec()
        d_rc, d_out, _ = self.cmd_runner([self.docker_bin, "version", "--format", "{{.Server.Version}}"], 8.0)
        docker_ready = d_rc == 0
        docker_ver = (d_out or "").strip().splitlines()[0].strip() if (docker_ready and d_out.strip()) else ""
        container = self._inspect_managed_container()
        meta = read_private_json(self.managed_engine_meta_file)
        if not isinstance(meta, dict):
            meta = None
        disk = self._probe_data_partition_space()
        bridge_nat = self.probe_bridge_nat_preflight()
        can_manage = bool(container["exists"] and container["ownershipVerified"])
        idle_io_hardening = self._probe_idle_io_hardening(container=container)
        return {
            "ok": True,
            "providerId": self.provider_id,
            "dockerReady": docker_ready,
            "dockerVersion": docker_ver,
            "managedEngine": {
                "providerId": self.provider_id,
                "containerName": spec["containerName"],
                "defaultImage": spec["defaultImage"],
                "recommendedImages": list(spec["recommendedImages"]),
                "loopbackBind": spec["loopbackBind"],
                "port": int(spec["port"]),
                "memoryLimit": spec["memoryLimit"],
                "pidsLimit": spec["pidsLimit"],
                "readOnlyRootFs": bool(spec["readOnly"]),
                "configDir": str(self.engine_config_dir),
                "dataMountLogical": self.sandbox.default_logical_root,
                "exists": bool(container["exists"]),
                "running": bool(container["running"]),
                "status": str(container["status"]),
                "image": str(container["image"] or (meta or {}).get("image") or ""),
                "ownershipVerified": bool(container["ownershipVerified"]),
                "canStart": bool(can_manage and not container["running"]),
                "canStop": bool(can_manage and container["running"]),
                "canUninstall": bool(can_manage or (not container["exists"] and meta is not None)),
                "metadataPresent": meta is not None,
                "idleIoHardening": idle_io_hardening,
            },
            "diskSpace": disk,
            "bridgeNat": bridge_nat,
            "operations": self.list_engine_operations(),
        }
