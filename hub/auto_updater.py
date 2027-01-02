"""Smart idle-window auto-updater for Hub and subscribed plugins."""

from __future__ import annotations

import copy
import logging
import random
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import log_utils
from .auto_updater_eval import (
    _eligible_plugin_candidates as _eligible_plugin_candidates_impl,
    _evaluate_hub_update as _evaluate_hub_update_impl,
    _evaluate_plugin_updates as _evaluate_plugin_updates_impl,
    _scan_plugin_candidates as _scan_plugin_candidates_impl,
)
from .auto_updater_schedule import (
    CONFIG_FILENAME as CONFIG_FILENAME,
    DEFAULT_QUIET_START_HOUR as DEFAULT_QUIET_START_HOUR,
    EXECUTION_JITTER_MAX_SEC as EXECUTION_JITTER_MAX_SEC,
    EXECUTION_JITTER_MIN_SEC as EXECUTION_JITTER_MIN_SEC,
    FALLBACK_INACTIVITY_COOLDOWN_SEC as FALLBACK_INACTIVITY_COOLDOWN_SEC,
    FALLBACK_WINDOW_WAIT_SEC as FALLBACK_WINDOW_WAIT_SEC,
    IGNORED_NET_PREFIXES as IGNORED_NET_PREFIXES,
    INITIAL_CHECK_MAX_DELAY_SEC as INITIAL_CHECK_MAX_DELAY_SEC,
    INITIAL_CHECK_MIN_DELAY_SEC as INITIAL_CHECK_MIN_DELAY_SEC,
    MAX_CHECK_INTERVAL_SEC as MAX_CHECK_INTERVAL_SEC,
    MAX_CONSECUTIVE_FAILURES as MAX_CONSECUTIVE_FAILURES,
    MAX_HISTORY_ENTRIES as MAX_HISTORY_ENTRIES,
    MIN_CHECK_INTERVAL_SEC as MIN_CHECK_INTERVAL_SEC,
    PERMANENT_UPDATE_ERRORS as PERMANENT_UPDATE_ERRORS,
    PLUGIN_DEFER_RETRY_SEC as PLUGIN_DEFER_RETRY_SEC,
    PROFILE_PERSIST_INTERVAL_SEC as PROFILE_PERSIST_INTERVAL_SEC,
    PROFILE_PLUGIN_PROBE_INTERVAL_SEC as PROFILE_PLUGIN_PROBE_INTERVAL_SEC,
    PROFILE_SAMPLE_INTERVAL_SEC as PROFILE_SAMPLE_INTERVAL_SEC,
    QUIET_WINDOW_HOURS as QUIET_WINDOW_HOURS,
    REQUIRED_LEARNING_HOURS as REQUIRED_LEARNING_HOURS,
    STATE_FILENAME as STATE_FILENAME,
    TRANSIENT_BACKOFF_SEC as TRANSIENT_BACKOFF_SEC,
    USER_INACTIVITY_COOLDOWN_SEC as USER_INACTIVITY_COOLDOWN_SEC,
    WHOLE_DISK_RE as WHOLE_DISK_RE,
    HostLoadSampler as HostLoadSampler,
    IdleProfile as IdleProfile,
    _default_buckets as _default_buckets,
    _default_config as _default_config,
    _default_state as _default_state,
    _finite_number as _finite_number,
    _parse_proc_diskstats as _parse_proc_diskstats,
    _parse_proc_net_dev as _parse_proc_net_dev,
    _parse_proc_stat as _parse_proc_stat,
    _read_text_safe as _read_text_safe,
    probe_plugin_healthz as probe_plugin_healthz,
)
from .native_entry import UnixConnection as UnixConnection, plugin_socket_path as plugin_socket_path
from .operations import ACTIVE_OP_STATUSES
from .security import SecurityBoundaryError, atomic_write_private_json, ensure_private_dir, read_private_json
from .version import HUB_VERSION, parse_version


class AutoUpdater:
    """Coordinator for scheduled, smart-idle unattended Hub & plugin updates."""

    def __init__(
        self,
        *,
        installer: Any,
        hub_updater: Any,
        distribution: Any,
        operation_coordinator: Any,
        online_catalog: bool = True,
        wall_clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = time.monotonic,
        local_time_fn: Callable[[float], time.struct_time] = time.localtime,
        rand_uniform: Callable[[float, float], float] = random.uniform,
        load_sampler: HostLoadSampler | None = None,
        plugin_health_prober: Callable[[str], dict[str, Any]] | None = None,
        deploy_lock_factory: Callable[[Path], Any] | None = None,
        tick_interval_sec: float = PROFILE_SAMPLE_INTERVAL_SEC,
        update_center: Any | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.installer = installer
        self.hub_updater = hub_updater
        self.distribution = distribution
        self.operation_coordinator = operation_coordinator
        self.update_center = update_center
        self.online_catalog = bool(online_catalog)
        self.wall_clock = wall_clock
        self.monotonic_clock = monotonic_clock
        self.local_time_fn = local_time_fn
        self.rand_uniform = rand_uniform
        self.load_sampler = load_sampler or HostLoadSampler(monotonic_clock=monotonic_clock)
        self.plugin_health_prober = plugin_health_prober or (
            lambda pid: probe_plugin_healthz(pid, root=self.installer.root)
        )
        self._deploy_lock_factory = deploy_lock_factory
        self.tick_interval_sec = max(0.05, float(tick_interval_sec))
        self._logger = logger if logger is not None else getattr(installer, "logger", None)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._last_hub_activity_at: float | None = None
        self._inflight_requests = 0
        self._last_load_sample: dict[str, float] | None = None
        self._dirty_profile = False
        self._last_profile_persist_mono = float(self.monotonic_clock())
        self._last_profile_plugin_probe_mono: float | None = None
        self._last_plugin_activity_at: float | None = None

        self._config = self._load_config()
        self._state = self._load_state()
        self._profile = IdleProfile(self._state)
        self.reconcile_pending_hub_update()

    @property
    def _update_dir(self) -> Path:
        return self.installer.hub_root / "update"

    @property
    def _config_file(self) -> Path:
        return self._update_dir / CONFIG_FILENAME

    @property
    def _state_file(self) -> Path:
        return self._update_dir / STATE_FILENAME

    def _load_config(self) -> dict[str, Any]:
        default = _default_config()
        try:
            raw = read_private_json(self._config_file, default=default)
        except SecurityBoundaryError as exc:
            if exc.code != "CORRUPTED_STATE_JSON":
                raise
            log_utils.log_event(self._logger, logging.WARNING, "auto_update_config_unreadable",
                                error_code=exc.code)
            raw = default
        if not isinstance(raw, dict):
            return default
        return {
            "schemaVersion": 1,
            "autoUpdateHub": bool(raw.get("autoUpdateHub") is True),
            "autoUpdatePlugins": bool(raw.get("autoUpdatePlugins") is True),
            "includeThirdPartySources": bool(raw.get("includeThirdPartySources") is True),
        }

    def _load_state(self) -> dict[str, Any]:
        default = _default_state()
        try:
            raw = read_private_json(self._state_file, default=default)
        except SecurityBoundaryError as exc:
            if exc.code != "CORRUPTED_STATE_JSON":
                raise
            # The failure/paused state is not trustworthy; fail closed for
            # automatic installation while preserving the main Hub service.
            log_utils.log_event(self._logger, logging.WARNING, "auto_update_state_unreadable",
                                error_code=exc.code)
            self._config = _default_config()
            self._persist_config_locked()
            return default
        if not isinstance(raw, dict):
            self._config = _default_config()
            self._persist_config_locked()
            return default
        merged = {**default, **raw}
        for key in ("lastCheckAt", "nextCheckAt", "pendingCheckDiscoveredAt", "pendingExecutionNotBefore",
                    "totalSampleHours", "baselineCpuPct", "baselineDiskKBps", "baselineNetKBps"):
            if not _finite_number(merged[key]):
                merged[key] = default[key]
        failures = merged["failures"]
        valid_failures = {k: rec for k, rec in failures.items()
                          if isinstance(rec, dict) and isinstance(rec.get("version"), str) and rec["version"]
                          and type(rec.get("count")) is int and rec["count"] >= 1
                          and type(rec.get("paused")) is bool
                          and (rec["paused"] or _finite_number(rec.get("backoffUntil")))} if isinstance(failures, dict) else {}
        if not isinstance(failures, dict) or len(valid_failures) != len(failures):
            # A damaged failure/pause record must not silently re-enable retries.
            log_utils.log_event(self._logger, logging.WARNING, "auto_update_failure_state_invalid")
            self._config = _default_config()
            self._persist_config_locked()
        merged["failures"] = valid_failures
        if not isinstance(merged.get("dedupEvents"), dict):
            merged["dedupEvents"] = {}
        if not isinstance(merged.get("history"), list):
            merged["history"] = []
        merged["history"] = [entry for entry in merged["history"] if isinstance(entry, dict)][:MAX_HISTORY_ENTRIES]
        return merged

    def _persist_config_locked(self) -> None:
        ensure_private_dir(self._update_dir, mode=0o700)
        atomic_write_private_json(self._config_file, self._config)

    def _persist_state_locked(self) -> None:
        ensure_private_dir(self._update_dir, mode=0o700)
        atomic_write_private_json(self._state_file, self._state)
        self._dirty_profile = False
        self._last_profile_persist_mono = float(self.monotonic_clock())

    def get_config(self) -> dict[str, bool]:
        with self._lock:
            return {
                "autoUpdateHub": bool(self._config["autoUpdateHub"]),
                "autoUpdatePlugins": bool(self._config["autoUpdatePlugins"]),
                "includeThirdPartySources": bool(self._config["includeThirdPartySources"]),
            }

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        allowed = {"autoUpdateHub", "autoUpdatePlugins", "includeThirdPartySources"}
        if not isinstance(updates, dict) or not set(updates.keys()) <= allowed or not updates:
            raise ValueError("无效的自动更新配置参数。")
        for key, val in updates.items():
            if type(val) is not bool:
                raise ValueError(f"字段 {key} 必须为布尔值。")
        with self._lock:
            was_enabled = self._config["autoUpdateHub"] or self._config["autoUpdatePlugins"]
            for key, val in updates.items():
                self._config[key] = val
            self._persist_config_locked()
            now_enabled = self._config["autoUpdateHub"] or self._config["autoUpdatePlugins"]
            now = float(self.wall_clock())
            if now_enabled and not was_enabled:
                delay = max(0.0, float(self.rand_uniform(INITIAL_CHECK_MIN_DELAY_SEC, INITIAL_CHECK_MAX_DELAY_SEC)))
                self._state["nextCheckAt"] = int(now + delay)
                self._persist_state_locked()
            elif not now_enabled:
                self._state["pendingCheckDiscoveredAt"] = None
                self._state["pendingExecutionNotBefore"] = None
                self._persist_state_locked()
        self._wake_event.set()
        log_utils.log_event(
            self._logger,
            logging.INFO,
            "auto_update_config_changed",
            auto_hub=self._config["autoUpdateHub"],
            auto_plugins=self._config["autoUpdatePlugins"],
            include_third_party=self._config["includeThirdPartySources"],
            persist=True,
        )
        return self.status()

    def record_hub_activity(self) -> None:
        now = float(self.wall_clock())
        with self._lock:
            self._last_hub_activity_at = now

    def begin_user_request(self) -> None:
        with self._lock:
            self._inflight_requests += 1

    def end_user_request(self) -> None:
        with self._lock:
            self._inflight_requests = max(0, self._inflight_requests - 1)

    def clear_pause(self, target_key: str) -> None:
        with self._lock:
            changed = False
            if self._state["failures"].pop(target_key, None) is not None:
                changed = True
            if self._state["dedupEvents"].pop(target_key, None) is not None:
                changed = True
            if changed:
                self._persist_state_locked()

    def _append_history_locked(
        self,
        *,
        target_type: str,
        target_id: str,
        target_name: str,
        from_version: str,
        to_version: str,
        status: str,
        reason: str,
        dedup_key: str | None = None,
    ) -> bool:
        if dedup_key is not None:
            sig = f"{status}:{to_version}:{reason}"
            if self._state["dedupEvents"].get(dedup_key) == sig:
                return False
            self._state["dedupEvents"][dedup_key] = sig
        else:
            self._state["dedupEvents"].pop(f"{target_type}:{target_id}" if target_type == "plugin" else "hub", None)
        entry = {
            "timestamp": int(self.wall_clock()),
            "targetType": target_type,
            "targetId": target_id,
            "targetName": target_name,
            "fromVersion": from_version,
            "toVersion": to_version,
            "status": status,
            "reason": reason[:160],
        }
        history = [entry, *(item for item in self._state["history"] if isinstance(item, dict))]
        self._state["history"] = history[:MAX_HISTORY_ENTRIES]
        return True

    def _record_failure_locked(
        self,
        *,
        target_key: str,
        target_type: str,
        target_id: str,
        target_name: str,
        from_version: str,
        to_version: str,
        error_code: str,
        message: str,
    ) -> None:
        now = float(self.wall_clock())
        permanent = error_code in PERMANENT_UPDATE_ERRORS
        prev = self._state["failures"].get(target_key)
        if isinstance(prev, dict) and prev.get("version") == to_version:
            count = int(prev.get("count") or 0) + 1
        else:
            count = 1
        paused = permanent or count >= MAX_CONSECUTIVE_FAILURES
        backoff = 0
        if not paused:
            backoff = TRANSIENT_BACKOFF_SEC[min(count - 1, len(TRANSIENT_BACKOFF_SEC) - 1)]
            cur_next = self._state.get("nextCheckAt")
            if cur_next is None or float(cur_next) > now + backoff:
                self._state["nextCheckAt"] = int(now + backoff)
        pause_reason = (
            message
            if permanent
            else f"连续 {count} 次自动更新失败，已暂停此版本重试（{message}）"
            if paused
            else message
        )
        self._state["failures"][target_key] = {
            "targetType": target_type,
            "targetId": target_id,
            "targetName": target_name,
            "version": to_version,
            "count": count,
            "paused": paused,
            "pausedAt": int(now) if paused else None,
            "backoffUntil": None if paused else int(now + backoff),
            "reason": pause_reason[:160],
        }
        self._append_history_locked(
            target_type=target_type,
            target_id=target_id,
            target_name=target_name,
            from_version=from_version,
            to_version=to_version,
            status="failed",
            reason=pause_reason,
        )
        log_utils.log_event(
            self._logger,
            logging.WARNING,
            "auto_update_target_paused" if paused else "auto_update_attempt_failed",
            target=target_key,
            from_version=from_version,
            to_version=to_version,
            error_code=error_code,
            failures=count,
            paused=paused,
        )

    def _is_target_blocked_locked(self, target_key: str, version: str, now: float) -> bool:
        rec = self._state["failures"].get(target_key)
        if not isinstance(rec, dict) or rec.get("version") != version:
            return False
        if rec.get("paused") is True:
            return True
        backoff_until = rec.get("backoffUntil")
        return isinstance(backoff_until, (int, float)) and now < float(backoff_until)

    def reconcile_pending_hub_update(self) -> None:
        with self._lock:
            pending = self._state.get("pendingAutoHub")
            if not isinstance(pending, dict):
                return
            to_ver = str(pending.get("toVersion") or "")
            from_ver = str(pending.get("fromVersion") or "")
            if not to_ver:
                self._state["pendingAutoHub"] = None
                self._persist_state_locked()
                log_utils.log_event(
                    self._logger,
                    logging.INFO,
                    "auto_update_hub_reconciled",
                    from_version=from_ver,
                    to_version=HUB_VERSION,
                    persist=True,
                )
                return
            try:
                reached = parse_version(HUB_VERSION) >= parse_version(to_ver)
            except ValueError:
                reached = HUB_VERSION == to_ver
            if reached:
                self._state["failures"].pop("hub", None)
                self._append_history_locked(
                    target_type="hub",
                    target_id="hub",
                    target_name="Hub 本体",
                    from_version=from_ver,
                    to_version=HUB_VERSION,
                    status="succeeded",
                    reason="空闲时段自动更新成功",
                )
                self._state["pendingAutoHub"] = None
                self._persist_state_locked()
                log_utils.log_event(
                    self._logger,
                    logging.INFO,
                    "auto_update_hub_reconciled",
                    from_version=from_ver,
                    to_version=HUB_VERSION,
                    persist=True,
                )
                return
            try:
                hub_status = self.hub_updater.status()
            except SecurityBoundaryError:
                # A failed status read says nothing about the dispatched update.
                return
            if hub_status.get("status") == "installing":
                return
            msg = str(hub_status.get("message") or "Hub 自动更新未完成")
            err_code = "UPDATE_FAILED"
            if "已关闭自动更新" in msg:
                err_code = "AUTO_UPDATE_DISABLED"
            elif "暂停在线推送" in msg:
                err_code = "UPDATE_SUPPRESSED"
            self._record_failure_locked(
                target_key="hub",
                target_type="hub",
                target_id="hub",
                target_name="Hub 本体",
                from_version=from_ver,
                to_version=to_ver,
                error_code=err_code,
                message=msg,
            )
            self._state["pendingAutoHub"] = None
            self._persist_state_locked()

    def _current_idle_evaluation(self, *, now: float, sample: dict[str, float] | None) -> tuple[bool, str, float]:
        local_tm = self.local_time_fn(now)
        in_window = local_tm.tm_hour in self._profile.window_hours()
        discovered_at = self._state.get("pendingCheckDiscoveredAt")
        starved = (
            isinstance(discovered_at, (int, float))
            and (now - float(discovered_at)) >= FALLBACK_WINDOW_WAIT_SEC
        )
        if not in_window and not starved:
            return False, f"等待偏好空闲时段（{self._profile.window_label()}）", USER_INACTIVITY_COOLDOWN_SEC
        cooldown = USER_INACTIVITY_COOLDOWN_SEC if in_window else FALLBACK_INACTIVITY_COOLDOWN_SEC
        with self._lock:
            inflight = self._inflight_requests
            last_hub_act = self._last_hub_activity_at
        if inflight > 0:
            return False, "正在处理管理面板请求", cooldown
        if last_hub_act is not None and (now - last_hub_act) < cooldown:
            return False, "近期有面板操作", cooldown
        active_ops = [
            op for op in self.operation_coordinator.list_operations()
            if isinstance(op, dict) and op.get("operationStatus") in ACTIVE_OP_STATUSES
        ]
        if active_ops:
            return False, "存在进行中的插件操作", cooldown
        if self.update_center is not None and self.update_center.has_active_batch():
            return False, "存在进行中的手动批量更新", cooldown
        try:
            if self.hub_updater.status().get("status") == "installing":
                return False, "Hub 更新正在进行中", cooldown
        except SecurityBoundaryError:
            return False, "无法查询 Hub 更新状态", cooldown
        load_ok, load_reason = self._profile.is_host_load_idle(
            sample, proc_available=self.load_sampler.proc_available()
        )
        if not load_ok:
            return False, load_reason, cooldown
        return True, "", cooldown

    def _probe_installed_plugins_activity(self, *, cooldown: float, now: float) -> dict[str, dict[str, Any]]:
        probes: dict[str, dict[str, Any]] = {}
        managed = self.installer._load_valid_managed_states()
        for plugin_id in sorted(managed):
            probe = self.plugin_health_prober(plugin_id)
            last_act = probe.get("lastUserActivityAt")
            probe["userRecentlyActive"] = bool(last_act is not None and (now - float(last_act)) < cooldown)
            probes[plugin_id] = probe
        return probes

    def _refresh_plugin_activity(self, mono_now: float) -> None:
        self._last_profile_plugin_probe_mono = mono_now
        try:
            managed = self.installer._load_valid_managed_states()
        except Exception:
            return
        if not managed:
            return
        max_act: float | None = None
        for pid in sorted(managed):
            try:
                probe = self.plugin_health_prober(pid)
            except Exception:
                continue
            last_act = probe.get("lastUserActivityAt") if isinstance(probe, dict) else None
            if isinstance(last_act, (int, float)) and not isinstance(last_act, bool):
                val = float(last_act)
                if max_act is None or val > max_act:
                    max_act = val
        if max_act is not None:
            with self._lock:
                if self._last_plugin_activity_at is None or max_act > self._last_plugin_activity_at:
                    self._last_plugin_activity_at = max_act

    def _sample_profile_locked(self, now: float, sample: dict[str, float] | None) -> None:
        local_tm = self.local_time_fn(now)
        hour_key = f"{local_tm.tm_year:04d}-{local_tm.tm_mon:02d}-{local_tm.tm_mday:02d}-{local_tm.tm_hour:02d}"
        user_active = (
            self._inflight_requests > 0
            or (
                self._last_hub_activity_at is not None
                and (now - self._last_hub_activity_at) < PROFILE_SAMPLE_INTERVAL_SEC * 2
            )
            or (
                self._last_plugin_activity_at is not None
                and (now - self._last_plugin_activity_at) < PROFILE_PLUGIN_PROBE_INTERVAL_SEC + PROFILE_SAMPLE_INTERVAL_SEC
            )
        )
        self._profile.record_sample(
            hour=local_tm.tm_hour,
            hour_key=hour_key,
            user_active=user_active,
            load_sample=sample,
        )
        self._dirty_profile = True

    def _acquire_deploy_lock(self):
        if self._deploy_lock_factory is not None:
            return self._deploy_lock_factory(self.installer.root)
        from .server import _deploy_lock

        return _deploy_lock(self.installer.root)

    def _schedule_next_check_locked(self, now: float) -> None:
        interval = max(1.0, float(self.rand_uniform(MIN_CHECK_INTERVAL_SEC, MAX_CHECK_INTERVAL_SEC)))
        self._state["lastCheckAt"] = int(now)
        self._state["nextCheckAt"] = int(now + interval)

    _evaluate_hub_update = _evaluate_hub_update_impl
    _eligible_plugin_candidates = _eligible_plugin_candidates_impl
    _scan_plugin_candidates = _scan_plugin_candidates_impl
    _evaluate_plugin_updates = _evaluate_plugin_updates_impl

    def run_once(self) -> None:
        # A dispatched update can fail without restarting Hub. Reconcile that
        # terminal status even when the user has since disabled auto updates.
        self.reconcile_pending_hub_update()
        now = float(self.wall_clock())
        mono_now = float(self.monotonic_clock())
        if (
            self._last_profile_plugin_probe_mono is None
            or (mono_now - self._last_profile_plugin_probe_mono) >= PROFILE_PLUGIN_PROBE_INTERVAL_SEC
        ):
            self._refresh_plugin_activity(mono_now)
        sample = self.load_sampler.sample()
        self._last_load_sample = sample

        with self._lock:
            self._sample_profile_locked(now, sample)
            cfg = dict(self._config)
            enabled = bool(cfg["autoUpdateHub"] or cfg["autoUpdatePlugins"])
            if not enabled:
                if self._dirty_profile and (float(self.monotonic_clock()) - self._last_profile_persist_mono) >= PROFILE_PERSIST_INTERVAL_SEC:
                    self._persist_state_locked()
                return
            next_check = self._state.get("nextCheckAt")
            has_pending = self._state.get("pendingCheckDiscoveredAt") is not None
            due_for_check = next_check is None or now >= float(next_check)
            if not due_for_check and not has_pending:
                if self._dirty_profile and (float(self.monotonic_clock()) - self._last_profile_persist_mono) >= PROFILE_PERSIST_INTERVAL_SEC:
                    self._persist_state_locked()
                return
            if due_for_check:
                self._schedule_next_check_locked(now)
                self._persist_state_locked()
            not_before = self._state.get("pendingExecutionNotBefore")

        if not due_for_check and has_pending:
            if not_before is not None and now < float(not_before):
                with self._lock:
                    if self._dirty_profile and (float(self.monotonic_clock()) - self._last_profile_persist_mono) >= PROFILE_PERSIST_INTERVAL_SEC:
                        self._persist_state_locked()
                return
            idle_ok, _reason, _cooldown = self._current_idle_evaluation(now=now, sample=sample)
            if not idle_ok:
                with self._lock:
                    if self._dirty_profile and (float(self.monotonic_clock()) - self._last_profile_persist_mono) >= PROFILE_PERSIST_INTERVAL_SEC:
                        self._persist_state_locked()
                return
            if not_before is None:
                with self._lock:
                    if self._state.get("pendingExecutionNotBefore") is None:
                        jitter = max(0.0, float(self.rand_uniform(EXECUTION_JITTER_MIN_SEC, EXECUTION_JITTER_MAX_SEC)))
                        self._state["pendingExecutionNotBefore"] = int(now + jitter)
                        self._persist_state_locked()
                    not_before_now = float(self._state["pendingExecutionNotBefore"])
                if now < not_before_now:
                    return

        pending_hub = False
        if cfg["autoUpdateHub"]:
            started_or_failed, pending_hub = self._evaluate_hub_update(now=now, sample=sample)
            if started_or_failed:
                return

        pending_plugins = False
        if cfg["autoUpdatePlugins"] and not pending_hub:
            pending_plugins = self._evaluate_plugin_updates(
                now=now,
                sample=sample,
                include_third_party=bool(cfg["includeThirdPartySources"]),
            )

        with self._lock:
            if pending_hub is False and pending_plugins is False:
                changed = False
                if self._state.get("pendingCheckDiscoveredAt") is not None:
                    self._state["pendingCheckDiscoveredAt"] = None
                    changed = True
                if self._state.get("pendingExecutionNotBefore") is not None:
                    self._state["pendingExecutionNotBefore"] = None
                    changed = True
                if changed or (
                    self._dirty_profile
                    and (float(self.monotonic_clock()) - self._last_profile_persist_mono) >= PROFILE_PERSIST_INTERVAL_SEC
                ):
                    self._persist_state_locked()
            elif self._dirty_profile and (
                float(self.monotonic_clock()) - self._last_profile_persist_mono
            ) >= PROFILE_PERSIST_INTERVAL_SEC:
                self._persist_state_locked()

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_once()
            except Exception as exc:
                log_utils.log_event(
                    self._logger,
                    logging.ERROR,
                    "auto_updater_loop_error",
                    exc_type=type(exc).__name__,
                    exc_info=True,
                )
            self._wake_event.wait(timeout=self.tick_interval_sec)
            self._wake_event.clear()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake_event.clear()
            self._thread = threading.Thread(target=self._loop, name="hub-auto-updater", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        with self._lock:
            if self._dirty_profile:
                try:
                    self._persist_state_locked()
                except OSError:
                    pass

    def status(self) -> dict[str, Any]:
        now = float(self.wall_clock())
        with self._lock:
            cfg = {
                "autoUpdateHub": bool(self._config["autoUpdateHub"]),
                "autoUpdatePlugins": bool(self._config["autoUpdatePlugins"]),
                "includeThirdPartySources": bool(self._config["includeThirdPartySources"]),
            }
            sample_hours = int(self._state.get("totalSampleHours") or 0)
            learning = self._profile.is_learning()
            window_hours = self._profile.window_hours()
            window_label = self._profile.window_label()
            last_check_at = self._state.get("lastCheckAt")
            next_check_at = self._state.get("nextCheckAt")
            history = copy.deepcopy(self._state.get("history") or [])
            paused_targets = [
                {
                    "targetKey": key,
                    "targetName": str(rec.get("targetName") or key),
                    "version": str(rec.get("version") or ""),
                    "reason": str(rec.get("reason") or ""),
                    "pausedAt": rec.get("pausedAt"),
                }
                for key, rec in sorted(self._state.get("failures", {}).items())
                if isinstance(rec, dict) and rec.get("paused") is True
            ]
            last_sample = self._last_load_sample
            enabled = cfg["autoUpdateHub"] or cfg["autoUpdatePlugins"]

        idle_ok, idle_reason, _ = self._current_idle_evaluation(now=now, sample=last_sample)
        if not enabled:
            summary_text = "自动更新未开启"
        elif history:
            latest = history[0]
            outcome_label = {
                "succeeded": "已自动更新至",
                "failed": "自动更新失败",
                "skipped": "已跳过自动更新",
                "deferred": "已推迟自动更新",
            }.get(str(latest.get("status") or ""), "已记录")
            ver_text = f" {latest.get('toVersion')}" if latest.get("toVersion") else ""
            summary_text = f"最近：{latest.get('targetName') or latest.get('targetId')} {outcome_label}{ver_text}"
        elif learning:
            summary_text = f"正在学习使用习惯，当前优先在 {window_label} 执行自动更新"
        else:
            summary_text = f"已识别偏好空闲时段 {window_label}"

        return {
            "config": cfg,
            "idleProfile": {
                "learning": learning,
                "sampleHours": sample_hours,
                "requiredSampleHours": REQUIRED_LEARNING_HOURS,
                "windowHours": window_hours,
                "windowLabel": window_label,
                "currentlyIdle": idle_ok,
                "idleReason": "" if idle_ok else idle_reason,
            },
            "lastCheckAt": last_check_at,
            "nextCheckAt": next_check_at,
            "summary": {
                "text": summary_text,
                "lastOutcome": history[0] if history else None,
            },
            "pausedTargets": paused_targets,
            "history": history,
        }
