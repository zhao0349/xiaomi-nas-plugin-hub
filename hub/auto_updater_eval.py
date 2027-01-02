"""Hub and plugin update candidate evaluation and execution helpers for AutoUpdater."""

from __future__ import annotations

import logging
from typing import Any

from . import log_utils
from .auto_updater_schedule import (
    EXECUTION_JITTER_MAX_SEC,
    EXECUTION_JITTER_MIN_SEC,
    PLUGIN_DEFER_RETRY_SEC,
)
from .installer import HubError
from .manifest import compare_semver
from .market_sources import OFFICIAL
from .operations import OperationConflictError
from .security import SecurityBoundaryError
from .version import HUB_VERSION


def _evaluate_hub_update(
    self,
    *,
    now: float,
    sample: dict[str, float] | None,
) -> tuple[bool, bool | None]:
    """Return (attempted_or_started_hub, has_pending_work); None means unknown."""
    if self.update_center is not None and self.update_center.is_ignored("hub", None):
        return False, False
    try:
        release = self.hub_updater.inspect_release()
    except SecurityBoundaryError:
        return False, None
    if not release or not release.get("hasUpdate"):
        return False, False
    if release.get("suppressed"):
        return False, False
    target_ver = str(release["version"])
    if self.update_center is not None and self.update_center.is_ignored("hub", target_ver):
        return False, False
    if not release.get("autoUpdateAllowed"):
        log_utils.log_event(self._logger, logging.DEBUG, "auto_update_skipped", target="hub", to_version=target_ver, reason="auto_update_disabled")
        with self._lock:
            if self._append_history_locked(
                target_type="hub",
                target_id="hub",
                target_name="Hub 本体",
                from_version=HUB_VERSION,
                to_version=target_ver,
                status="skipped",
                reason="该 Hub 版本已关闭自动更新",
                dedup_key="hub",
            ):
                self._persist_state_locked()
        return False, False
    with self._lock:
        if self._is_target_blocked_locked("hub", target_ver, now):
            return False, False

    idle_ok, idle_reason, cooldown = self._current_idle_evaluation(now=now, sample=sample)
    if not idle_ok:
        log_utils.log_event(self._logger, logging.DEBUG, "auto_update_deferred", target="hub", to_version=target_ver, reason=idle_reason)
        with self._lock:
            changed = False
            if self._state.get("pendingCheckDiscoveredAt") is None:
                self._state["pendingCheckDiscoveredAt"] = int(now)
                changed = True
            if self._append_history_locked(
                target_type="hub",
                target_id="hub",
                target_name="Hub 本体",
                from_version=HUB_VERSION,
                to_version=target_ver,
                status="deferred",
                reason=idle_reason,
                dedup_key="hub",
            ):
                changed = True
            if changed:
                self._persist_state_locked()
        return False, True

    with self._lock:
        changed = False
        if self._state.get("pendingCheckDiscoveredAt") is None:
            self._state["pendingCheckDiscoveredAt"] = int(now)
            changed = True
        if self._state.get("pendingExecutionNotBefore") is None:
            jitter = max(0.0, float(self.rand_uniform(EXECUTION_JITTER_MIN_SEC, EXECUTION_JITTER_MAX_SEC)))
            self._state["pendingExecutionNotBefore"] = int(now + jitter)
            changed = True
        if changed:
            self._persist_state_locked()
        not_before = float(self._state["pendingExecutionNotBefore"])

    if now < not_before:
        return False, True

    probes = self._probe_installed_plugins_activity(cooldown=cooldown, now=now)
    for pid, probe in probes.items():
        if probe.get("deferUpdate") or probe.get("userRecentlyActive"):
            reason = str(probe.get("deferReason") or f"插件「{pid}」当前正在使用中")
            with self._lock:
                self._state["pendingExecutionNotBefore"] = int(now + PLUGIN_DEFER_RETRY_SEC)
                self._append_history_locked(
                    target_type="hub",
                    target_id="hub",
                    target_name="Hub 本体",
                    from_version=HUB_VERSION,
                    to_version=target_ver,
                    status="deferred",
                    reason=reason,
                    dedup_key="hub",
                )
                self._persist_state_locked()
            return False, True

    with self._lock:
        self._state["pendingAutoHub"] = {
            "fromVersion": HUB_VERSION,
            "toVersion": target_ver,
            "startedAt": int(now),
        }
        self._state["pendingCheckDiscoveredAt"] = None
        self._state["pendingExecutionNotBefore"] = None
        self._persist_state_locked()

    try:
        log_utils.log_event(
            self._logger,
            logging.INFO,
            "auto_update_triggered",
            target="hub",
            from_version=HUB_VERSION,
            to_version=target_ver,
            persist=True,
        )
        self.hub_updater.install_from_auto(target_ver, str(release["digest"]))
    except SecurityBoundaryError as exc:
        with self._lock:
            self._state["pendingAutoHub"] = None
            self._record_failure_locked(
                target_key="hub",
                target_type="hub",
                target_id="hub",
                target_name="Hub 本体",
                from_version=HUB_VERSION,
                to_version=target_ver,
                error_code=exc.code,
                message=exc.message,
            )
            self._persist_state_locked()
        return True, False
    return True, False

def _eligible_plugin_candidates(self, *, include_third_party: bool, now: float) -> tuple[list[dict[str, Any]], bool]:
    candidates, changed, _ = self._scan_plugin_candidates(include_third_party=include_third_party, now=now)
    return candidates, changed

def _scan_plugin_candidates(self, *, include_third_party: bool, now: float) -> tuple[list[dict[str, Any]], bool, bool]:
    catalog_incomplete = False
    if self.online_catalog:
        catalog_doc, error = self.distribution.catalog(cached=False)
        catalog_incomplete = bool(error)
        packages = catalog_doc.get("packages") or []
    else:
        status_doc = self.installer.catalog_status()
        packages = status_doc.get("packages") or []

    by_id = {pkg["id"]: pkg for pkg in packages if isinstance(pkg, dict) and isinstance(pkg.get("id"), str)}
    managed = self.installer._load_valid_managed_states()
    official_fp = self.installer._key_fingerprint(self.installer.public_key)
    candidates: list[dict[str, Any]] = []
    changed_history = False

    for plugin_id in sorted(managed):
        state, manifest = managed[plugin_id]
        pkg = by_id.get(plugin_id)
        if not pkg or pkg.get("suppressUpdate") is True:
            continue
        try:
            if compare_semver(str(pkg["version"]), str(manifest["version"])) <= 0:
                continue
        except ValueError:
            continue

        bound = self.installer.installed_source(state)
        if bound == "manual":
            continue
        if self.online_catalog:
            if pkg.get("sourceId") != bound or pkg.get("sourceIssue"):
                continue
        if bound != OFFICIAL and not include_third_party:
            continue

        target_key = f"plugin:{plugin_id}"
        target_ver = str(pkg["version"])
        from_ver = str(manifest["version"])
        plugin_name = str(manifest.get("name") or plugin_id)

        if self.update_center is not None and self.update_center.is_ignored(target_key, target_ver):
            continue

        if pkg.get("autoUpdate") is False:
            with self._lock:
                if self._append_history_locked(
                    target_type="plugin",
                    target_id=plugin_id,
                    target_name=plugin_name,
                    from_version=from_ver,
                    to_version=target_ver,
                    status="skipped",
                    reason="该插件版本已关闭自动更新",
                    dedup_key=target_key,
                ):
                    changed_history = True
            continue

        with self._lock:
            if self._is_target_blocked_locked(target_key, target_ver, now):
                continue

        expected_fp = pkg.get("sourceFingerprint") or official_fp
        compat_manifest = {
            "id": plugin_id,
            "version": target_ver,
            "pluginId": pkg.get("pluginId", manifest["pluginId"]),
            "port": pkg.get("port", manifest["port"]),
            **({"extension": pkg["extension"]} if "extension" in pkg else {}),
            **({"dataVersion": pkg["dataVersion"]} if "dataVersion" in pkg else {}),
            **({"minDataVersion": pkg["minDataVersion"]} if "minDataVersion" in pkg else {}),
        }
        try:
            _prev, compat = self.installer.evaluate_install_compatibility(
                compat_manifest,
                expected_fp,
                channel="online",
                source_id=bound,
                clean_mode="none",
            )
        except HubError as exc:
            with self._lock:
                if self._append_history_locked(
                    target_type="plugin",
                    target_id=plugin_id,
                    target_name=plugin_name,
                    from_version=from_ver,
                    to_version=target_ver,
                    status="skipped",
                    reason=str(exc),
                    dedup_key=target_key,
                ):
                    changed_history = True
            continue
        if str(compat.get("status") or "").startswith("incompatible_"):
            with self._lock:
                if self._append_history_locked(
                    target_type="plugin",
                    target_id=plugin_id,
                    target_name=plugin_name,
                    from_version=from_ver,
                    to_version=target_ver,
                    status="skipped",
                    reason=str(compat.get("message") or "数据版本不兼容，需手动处理"),
                    dedup_key=target_key,
                ):
                    changed_history = True
            continue

        candidates.append(
            {
                "id": plugin_id,
                "name": plugin_name,
                "fromVersion": from_ver,
                "toVersion": target_ver,
                "sourceId": bound,
            }
        )
    return candidates, changed_history, catalog_incomplete

def _evaluate_plugin_updates(
    self,
    *,
    now: float,
    sample: dict[str, float] | None,
    include_third_party: bool,
) -> bool | None:
    try:
        candidates, changed_history, catalog_incomplete = self._scan_plugin_candidates(
            include_third_party=include_third_party,
            now=now,
        )
    except Exception:
        return None

    if not candidates:
        if changed_history:
            with self._lock:
                self._persist_state_locked()
        return None if catalog_incomplete else False

    idle_ok, idle_reason, _ = self._current_idle_evaluation(now=now, sample=sample)
    if not idle_ok:
        first = candidates[0]
        with self._lock:
            changed = changed_history
            if self._state.get("pendingCheckDiscoveredAt") is None:
                self._state["pendingCheckDiscoveredAt"] = int(now)
                changed = True
            if self._append_history_locked(
                target_type="plugin",
                target_id=first["id"],
                target_name=first["name"],
                from_version=first["fromVersion"],
                to_version=first["toVersion"],
                status="deferred",
                reason=idle_reason,
                dedup_key=f"plugin:{first['id']}",
            ):
                changed = True
            if changed:
                self._persist_state_locked()
        return True

    with self._lock:
        changed = changed_history
        if self._state.get("pendingCheckDiscoveredAt") is None:
            self._state["pendingCheckDiscoveredAt"] = int(now)
            changed = True
        if self._state.get("pendingExecutionNotBefore") is None:
            jitter = max(0.0, float(self.rand_uniform(EXECUTION_JITTER_MIN_SEC, EXECUTION_JITTER_MAX_SEC)))
            self._state["pendingExecutionNotBefore"] = int(now + jitter)
            changed = True
        if changed:
            self._persist_state_locked()
        not_before = float(self._state["pendingExecutionNotBefore"])

    if now < not_before:
        return True

    remaining_pending = False
    deferred_by_plugin = False
    for idx, item in enumerate(candidates):
        if idx > 0:
            now = float(self.wall_clock())
            sample = self.load_sampler.sample()
        pid = item["id"]
        name = item["name"]
        from_ver = item["fromVersion"]
        to_ver = item["toVersion"]
        target_key = f"plugin:{pid}"

        idle_ok, idle_reason, cooldown = self._current_idle_evaluation(now=now, sample=sample)
        if not idle_ok:
            remaining_pending = True
            deferred_by_plugin = False
            with self._lock:
                changed = False
                if self._state.get("pendingExecutionNotBefore") is not None:
                    self._state["pendingExecutionNotBefore"] = None
                    changed = True
                if self._append_history_locked(
                    target_type="plugin",
                    target_id=pid,
                    target_name=name,
                    from_version=from_ver,
                    to_version=to_ver,
                    status="deferred",
                    reason=idle_reason,
                    dedup_key=target_key,
                ):
                    changed = True
                if changed:
                    self._persist_state_locked()
            break

        probe = self.plugin_health_prober(pid)
        last_act = probe.get("lastUserActivityAt")
        user_recent = bool(last_act is not None and (now - float(last_act)) < cooldown)
        if probe.get("deferUpdate") or user_recent:
            remaining_pending = True
            deferred_by_plugin = True
            defer_reason = str(probe.get("deferReason") or f"插件「{name}」当前正在使用中")
            with self._lock:
                if self._append_history_locked(
                    target_type="plugin",
                    target_id=pid,
                    target_name=name,
                    from_version=from_ver,
                    to_version=to_ver,
                    status="deferred",
                    reason=defer_reason,
                    dedup_key=target_key,
                ):
                    self._persist_state_locked()
            continue

        def _run_install(op_id: str, *, _pid: str = pid, _src: str = item["sourceId"]) -> dict[str, Any]:
            with self._acquire_deploy_lock():
                if self.online_catalog:
                    return self.distribution.install_online(
                        _pid,
                        clean_mode="none",
                        source_id=_src,
                        operation_id=op_id,
                        progress=self.operation_coordinator.update_progress,
                    )
                return self.installer.install(_pid, clean_mode="none")

        try:
            log_utils.log_event(
                self._logger,
                logging.INFO,
                "auto_update_triggered",
                target=pid,
                from_version=from_ver,
                to_version=to_ver,
                persist=True,
            )
            _status_code, op_res = self.operation_coordinator.run_operation(
                kind="plugin_install",
                target=pid,
                resource_key=target_key,
                lock_scopes=[target_key, "host:lifecycle"],
                title=f"自动更新插件 {name}",
                initial_stage="queued" if self.online_catalog else "installing",
                runner_fn=_run_install,
                error_mapper=lambda exc: (getattr(exc, "status_code", None) or 500,
                                          getattr(exc, "code", None) or "PLUGIN_INSTALL_FAILED",
                                          "插件自动更新失败，请查看 Hub 日志。"),
                wait_timeout_sec=None,
            )
        except OperationConflictError:
            remaining_pending = True
            deferred_by_plugin = True
            continue
        except (HubError, SecurityBoundaryError) as exc:
            err_code = str(getattr(exc, "code", None) or "PLUGIN_INSTALL_FAILED")
            with self._lock:
                self._record_failure_locked(
                    target_key=target_key,
                    target_type="plugin",
                    target_id=pid,
                    target_name=name,
                    from_version=from_ver,
                    to_version=to_ver,
                    error_code=err_code,
                    message="插件自动更新失败，请查看 Hub 日志。",
                )
                self._persist_state_locked()
        except Exception as exc:
            if getattr(exc, "code", None) == "DEPLOY_LOCKED":
                remaining_pending = True
                deferred_by_plugin = True
                continue
            with self._lock:
                self._record_failure_locked(
                    target_key=target_key,
                    target_type="plugin",
                    target_id=pid,
                    target_name=name,
                    from_version=from_ver,
                    to_version=to_ver,
                    error_code="PLUGIN_INSTALL_FAILED",
                    message="插件自动更新失败，请查看 Hub 日志。",
                )
                self._persist_state_locked()
        else:
            raw_ver = op_res.get("version") if isinstance(op_res, dict) else None
            installed_ver = raw_ver.strip() if isinstance(raw_ver, str) and raw_ver.strip() else to_ver
            if self.update_center is not None:
                self.update_center.on_plugin_installed(pid, installed_ver)
            with self._lock:
                self._state["failures"].pop(target_key, None)
                self._append_history_locked(
                    target_type="plugin",
                    target_id=pid,
                    target_name=name,
                    from_version=from_ver,
                    to_version=installed_ver,
                    status="succeeded",
                    reason="空闲时段自动更新成功",
                )
                self._persist_state_locked()
            log_utils.log_event(
                self._logger,
                logging.INFO,
                "auto_update_plugin_succeeded",
                target=pid,
                from_version=from_ver,
                to_version=installed_ver,
                persist=True,
            )

    if remaining_pending and deferred_by_plugin:
        with self._lock:
            self._state["pendingExecutionNotBefore"] = int(now + PLUGIN_DEFER_RETRY_SEC)
            self._persist_state_locked()
    return True if remaining_pending else (None if catalog_incomplete else False)
