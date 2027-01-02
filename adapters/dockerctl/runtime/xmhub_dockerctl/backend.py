"""DockerCtlBackend facade composing domain services and shared runtime state."""

from __future__ import annotations

import shutil
import socket
from http import HTTPStatus
from collections.abc import Collection
from hub.operations import ACTIVE_OP_STATUSES, reconcile_interrupted_operations
from hub.security import ensure_private_dir
from .cli_errors import COMPOSE_PROBE_CACHE_TTL_SEC, MAX_RETAINED_OPERATIONS, VALID_IMAGE_SORTS
from .compose_installer import EXTERNAL_COMPOSE_SEARCH_PATH, TRUSTED_COMPOSE_ARM64_SHA256S, _is_trusted_host_compose_binary
from .upgrade_engine import NO_HEALTHCHECK_STABILITY_SEC, UPGRADE_POLL_INTERVAL_SEC

import copy
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from collections.abc import Callable

from hub.notification_reporter import HubNotificationReporter
from hub.security import DataPoolSandbox, SecurityBoundaryError

from .cli_errors import (
    OVERVIEW_CACHE_TTL_SEC,
    OVERVIEW_PROBE_WORKERS,
    HostPrivilegeStore,
    _ContainerInspectResult,
    _default_cmd_runner,
)
from .compose_deploy import DockerComposeDeployService
from .compose_engine import DockerComposeEngineService
from .compose_service import DockerComposeService
from .containers import DockerContainerService
from .images import DockerImageService
from .operations import DockerOperationService
from .upgrade import DockerUpgradeService
from .upgrade_engine import DockerEngineClient


class DockerCtlBackend:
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
        self._operation_service = DockerOperationService(self)
        self._container_service = DockerContainerService(self)
        self._image_service = DockerImageService(self)
        self._compose_engine_service = DockerComposeEngineService(self)
        self._compose_deploy_service = DockerComposeDeployService(self)
        self._compose_service = DockerComposeService(self)
        self._upgrade_service = DockerUpgradeService(self)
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

    def _get_engine_client(self) -> DockerEngineClient:
        if self._engine_client is None:
            self._engine_client = DockerEngineClient()
        return self._engine_client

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

    def _report_operation_notification(self, *args: Any, **kwargs: Any) -> Any:
        return self._operation_service._report_operation_notification(*args, **kwargs)

    def _remove_operation_notification(self, *args: Any, **kwargs: Any) -> Any:
        return self._operation_service._remove_operation_notification(*args, **kwargs)

    def _persist_operations_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._operation_service._persist_operations_locked(*args, **kwargs)

    def _prune_operations_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._operation_service._prune_operations_locked(*args, **kwargs)

    def _create_operation(self, *args: Any, **kwargs: Any) -> Any:
        return self._operation_service._create_operation(*args, **kwargs)

    def _update_operation_progress(self, *args: Any, **kwargs: Any) -> Any:
        return self._operation_service._update_operation_progress(*args, **kwargs)

    def _find_active_operation(self, *args: Any, **kwargs: Any) -> Any:
        return self._operation_service._find_active_operation(*args, **kwargs)

    def _finish_operation_success(self, *args: Any, **kwargs: Any) -> Any:
        return self._operation_service._finish_operation_success(*args, **kwargs)

    def _finish_operation_error(self, *args: Any, **kwargs: Any) -> Any:
        return self._operation_service._finish_operation_error(*args, **kwargs)

    def get_operation(self, *args: Any, **kwargs: Any) -> Any:
        return self._operation_service.get_operation(*args, **kwargs)

    def list_operations(self, *args: Any, **kwargs: Any) -> Any:
        return self._operation_service.list_operations(*args, **kwargs)

    def _run_tracked_operation(self, *args: Any, **kwargs: Any) -> Any:
        return self._operation_service._run_tracked_operation(*args, **kwargs)

    def _validate_container_ref(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service._validate_container_ref(*args, **kwargs)

    def _container_rows(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service._container_rows(*args, **kwargs)

    def _fetch_container_stats(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service._fetch_container_stats(*args, **kwargs)

    def _probe_containers_snapshot(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service._probe_containers_snapshot(*args, **kwargs)

    def _inspect_containers_snapshot(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service._inspect_containers_snapshot(*args, **kwargs)

    def list_containers(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service.list_containers(*args, **kwargs)

    def _safe_containers_snapshot(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service._safe_containers_snapshot(*args, **kwargs)

    def _inspect_resources(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service._inspect_resources(*args, **kwargs)

    def list_storage_topology(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service.list_storage_topology(*args, **kwargs)

    def create_volume(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service.create_volume(*args, **kwargs)

    def create_network(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service.create_network(*args, **kwargs)

    def remove_resource(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service.remove_resource(*args, **kwargs)

    def _targets_include_protected_container(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service._targets_include_protected_container(*args, **kwargs)

    def _assert_not_protected_target(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service._assert_not_protected_target(*args, **kwargs)

    def container_action(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service.container_action(*args, **kwargs)

    def update_restart_policy(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service.update_restart_policy(*args, **kwargs)

    def get_container_logs(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service.get_container_logs(*args, **kwargs)

    def _validate_log_since(self, *args: Any, **kwargs: Any) -> Any:
        return self._container_service._validate_log_since(*args, **kwargs)

    def _load_image_meta(self, *args: Any, **kwargs: Any) -> Any:
        return self._image_service._load_image_meta(*args, **kwargs)

    def _fetch_raw_images_output(self, *args: Any, **kwargs: Any) -> Any:
        return self._image_service._fetch_raw_images_output(*args, **kwargs)

    def list_images(self, *args: Any, **kwargs: Any) -> Any:
        return self._image_service.list_images(*args, **kwargs)

    def _pull_docker_image_with_progress(self, *args: Any, **kwargs: Any) -> Any:
        return self._image_service._pull_docker_image_with_progress(*args, **kwargs)

    def pull_image(self, *args: Any, **kwargs: Any) -> Any:
        return self._image_service.pull_image(*args, **kwargs)

    def start_pull_image_operation(self, *args: Any, **kwargs: Any) -> Any:
        return self._image_service.start_pull_image_operation(*args, **kwargs)

    def remove_image(self, *args: Any, **kwargs: Any) -> Any:
        return self._image_service.remove_image(*args, **kwargs)

    def _managed_compose_bin_path(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_engine_service._managed_compose_bin_path(*args, **kwargs)

    def _is_managed_compose_regular_file(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_engine_service._is_managed_compose_regular_file(*args, **kwargs)

    def _load_compose_engine_meta(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_engine_service._load_compose_engine_meta(*args, **kwargs)

    def _default_find_trusted_native_compose_plugin(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_engine_service._default_find_trusted_native_compose_plugin(*args, **kwargs)

    def _verify_managed_compose_binary(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_engine_service._verify_managed_compose_binary(*args, **kwargs)

    def _probe_compose_engine(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_engine_service._probe_compose_engine(*args, **kwargs)

    def _probe_installed_engines(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_engine_service._probe_installed_engines(*args, **kwargs)

    def detect_compose_engine(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_engine_service.detect_compose_engine(*args, **kwargs)

    def install_compose_engine(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_engine_service.install_compose_engine(*args, **kwargs)

    def start_compose_engine_install_operation(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_engine_service.start_compose_engine_install_operation(*args, **kwargs)

    def uninstall_compose_engine(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_engine_service.uninstall_compose_engine(*args, **kwargs)

    def _verify_compose_volume_ownership(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_deploy_service._verify_compose_volume_ownership(*args, **kwargs)

    def _validate_stack_name(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_deploy_service._validate_stack_name(*args, **kwargs)

    def _load_existing_stack_env(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_deploy_service._load_existing_stack_env(*args, **kwargs)

    def _require_compose_engine(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_deploy_service._require_compose_engine(*args, **kwargs)

    def _build_compose_confirm_error(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_deploy_service._build_compose_confirm_error(*args, **kwargs)

    def _audit_compose_for_deploy(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_deploy_service._audit_compose_for_deploy(*args, **kwargs)

    def deploy_compose_stack(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_deploy_service.deploy_compose_stack(*args, **kwargs)

    def start_compose_deploy_operation(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_deploy_service.start_compose_deploy_operation(*args, **kwargs)

    def list_compose_stacks(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_service.list_compose_stacks(*args, **kwargs)

    def list_unconfirmed_compose_deployments(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_service.list_unconfirmed_compose_deployments(*args, **kwargs)

    def get_compose_stack(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_service.get_compose_stack(*args, **kwargs)

    def compose_stack_action(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_service.compose_stack_action(*args, **kwargs)

    def pull_compose_stack(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_service.pull_compose_stack(*args, **kwargs)

    def start_compose_pull_operation(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_service.start_compose_pull_operation(*args, **kwargs)

    def down_compose_stack(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_service.down_compose_stack(*args, **kwargs)

    def start_compose_down_operation(self, *args: Any, **kwargs: Any) -> Any:
        return self._compose_service.start_compose_down_operation(*args, **kwargs)

    def _container_upgrade_tx_path(self, *args: Any, **kwargs: Any) -> Any:
        return self._upgrade_service._container_upgrade_tx_path(*args, **kwargs)

    def _save_container_upgrade_tx(self, *args: Any, **kwargs: Any) -> Any:
        return self._upgrade_service._save_container_upgrade_tx(*args, **kwargs)

    def _load_all_container_upgrade_txs(self, *args: Any, **kwargs: Any) -> Any:
        return self._upgrade_service._load_all_container_upgrade_txs(*args, **kwargs)

    def _try_inspect_container(self, *args: Any, **kwargs: Any) -> Any:
        return self._upgrade_service._try_inspect_container(*args, **kwargs)

    def list_pending_container_upgrades(self, *args: Any, **kwargs: Any) -> Any:
        return self._upgrade_service.list_pending_container_upgrades(*args, **kwargs)

    def _prepare_container_upgrade(self, *args: Any, **kwargs: Any) -> Any:
        return self._upgrade_service._prepare_container_upgrade(*args, **kwargs)

    def upgrade_container(self, *args: Any, **kwargs: Any) -> Any:
        return self._upgrade_service.upgrade_container(*args, **kwargs)

    def start_container_upgrade_operation(self, *args: Any, **kwargs: Any) -> Any:
        return self._upgrade_service.start_container_upgrade_operation(*args, **kwargs)

    def recover_container_upgrade(self, *args: Any, **kwargs: Any) -> Any:
        return self._upgrade_service.recover_container_upgrade(*args, **kwargs)
