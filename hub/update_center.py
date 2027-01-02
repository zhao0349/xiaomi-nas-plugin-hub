"""Unified update coordination: TTL-backed status, ignore rules, and resumable batch updates."""

from __future__ import annotations

import copy
import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import log_utils
from .installer import HubError
from .manifest import PLUGIN_ID_RE as PLUGIN_ID_RE, compare_semver as compare_semver
from .market_sources import OFFICIAL
from .security import SecurityBoundaryError, atomic_write_private_json, ensure_private_dir, read_private_json
from .update_center_batch import (
    ACTIVE_BATCH_STATUSES as ACTIVE_BATCH_STATUSES,
    HUB_WATCH_INTERVAL_SEC as HUB_WATCH_INTERVAL_SEC,
    MAX_BATCH_TARGETS as MAX_BATCH_TARGETS,
    TERMINAL_BATCH_STATUSES as TERMINAL_BATCH_STATUSES,
    _batch_notification_id as _batch_notification_id_impl,
    _canonical_target_key as _canonical_target_key,
    _current_batch_copy as _current_batch_copy_impl,
    _fail_hub_batch as _fail_hub_batch_impl,
    _finalize_plugin_queue as _finalize_plugin_queue_impl,
    _push_batch_notification as _push_batch_notification_impl,
    _run_plugin_queue as _run_plugin_queue_impl,
    _safe_compare_hub as _safe_compare_hub,
    _safe_compare_semver as _safe_compare_semver,
    _start_hub_watch as _start_hub_watch_impl,
    _start_plugin_queue_thread as _start_plugin_queue_thread_impl,
    _validate_target_key as _validate_target_key,
    cancel_batch as cancel_batch_impl,
    has_active_batch as has_active_batch_impl,
    reconcile_on_boot as reconcile_on_boot_impl,
    start_batch as start_batch_impl,
)
from .version import HUB_VERSION, parse_version as parse_version

IGNORES_FILENAME = "update-ignores.json"
BATCH_FILENAME = "batch-update.json"


class UpdateCenter:
    """Single source of truth for Hub & plugin update checks, ignore rules, and batch updates."""

    def __init__(
        self,
        *,
        installer: Any,
        hub_updater: Any,
        distribution: Any,
        operation_coordinator: Any,
        notification_center: Any | None = None,
        auto_updater: Any | None = None,
        online_catalog: bool = True,
        wall_clock: Callable[[], float] = time.time,
        deploy_lock_factory: Callable[[Path], Any] | None = None,
        hub_watch_interval_sec: float = HUB_WATCH_INTERVAL_SEC,
        logger: logging.Logger | None = None,
    ) -> None:
        self.installer = installer
        self.hub_updater = hub_updater
        self.distribution = distribution
        self.operation_coordinator = operation_coordinator
        self.notification_center = notification_center
        self.auto_updater = auto_updater
        self.online_catalog = bool(online_catalog)
        self.wall_clock = wall_clock
        self._deploy_lock_factory = deploy_lock_factory
        self._hub_watch_interval_sec = max(0.05, float(hub_watch_interval_sec))
        self._logger = logger if logger is not None else getattr(installer, "logger", None)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._worker_batch_id: str | None = None
        self._hub_watch_thread: threading.Thread | None = None
        self._hub_watch_batch_id: str | None = None

        self._ignores: dict[str, dict[str, Any]] = self._load_ignores()
        self._batch: dict[str, Any] | None = self._load_batch()

    @property
    def _update_dir(self) -> Path:
        return self.installer.hub_root / "update"

    @property
    def _ignores_file(self) -> Path:
        return self._update_dir / IGNORES_FILENAME

    @property
    def _batch_file(self) -> Path:
        return self._update_dir / BATCH_FILENAME

    def _load_ignores(self) -> dict[str, dict[str, Any]]:
        raw = read_private_json(self._ignores_file, default={"schemaVersion": 1, "rules": {}})
        if not isinstance(raw, dict) or not isinstance(raw.get("rules"), dict):
            return {}
        rules: dict[str, dict[str, Any]] = {}
        for key, rec in raw["rules"].items():
            try:
                _target_type, _target_id, canonical_key = _canonical_target_key(key)
            except HubError:
                continue
            if not isinstance(rec, dict):
                continue
            mode = rec.get("mode")
            ignored_at = rec.get("ignoredAt")
            ts = int(ignored_at) if isinstance(ignored_at, (int, float)) and not isinstance(ignored_at, bool) else 0
            if mode == "all":
                rules[canonical_key] = {"mode": "all", "ignoredAt": ts}
            elif mode == "version" and isinstance(rec.get("version"), str):
                ver = rec["version"].strip()
                if _safe_compare_semver(ver, ver) == 0:
                    rules[canonical_key] = {"mode": "version", "version": ver, "ignoredAt": ts}
        return rules

    def _persist_ignores_locked(self) -> None:
        ensure_private_dir(self._update_dir, mode=0o700)
        atomic_write_private_json(
            self._ignores_file,
            {"schemaVersion": 1, "rules": copy.deepcopy(self._ignores)},
        )

    def _load_batch(self) -> dict[str, Any] | None:
        raw = read_private_json(self._batch_file, default={"schemaVersion": 1, "batch": None})
        if not isinstance(raw, dict):
            return None
        batch = raw.get("batch")
        if not isinstance(batch, dict) or not isinstance(batch.get("batchId"), str):
            return None
        if not isinstance(batch.get("items"), list):
            return None
        return batch

    def _persist_batch_locked(self) -> None:
        ensure_private_dir(self._update_dir, mode=0o700)
        atomic_write_private_json(
            self._batch_file,
            {"schemaVersion": 1, "batch": copy.deepcopy(self._batch)},
        )

    def _acquire_deploy_lock(self):
        if self._deploy_lock_factory is not None:
            return self._deploy_lock_factory(self.installer.root)
        from .server import _deploy_lock

        return _deploy_lock(self.installer.root)

    # ------------------------------------------------------------------
    # Ignore rules API
    # ------------------------------------------------------------------

    def get_ignore_rules(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._ignores)

    def is_ignored(self, target_key: str, candidate_version: str | None) -> bool:
        key = target_key.strip() if isinstance(target_key, str) else target_key
        with self._lock:
            rule = self._ignores.get(key)
            if not rule:
                return False
            if rule["mode"] == "all":
                return True
            if candidate_version is None or not str(candidate_version).strip():
                return False
            if rule["mode"] == "version":
                cmp = _safe_compare_semver(str(candidate_version).strip(), str(rule["version"]))
                if cmp is None:
                    return False
                return cmp <= 0
            return False

    def _prune_superseded_version_ignore_locked(self, target_key: str, latest_version: str | None) -> bool:
        if not latest_version:
            return False
        key = target_key.strip() if isinstance(target_key, str) else target_key
        rule = self._ignores.get(key)
        if not rule or rule.get("mode") != "version":
            return False
        cmp = _safe_compare_semver(str(latest_version).strip(), str(rule["version"]))
        if cmp is not None and cmp > 0:
            self._ignores.pop(key, None)
            return True
        return False

    def set_ignore(
        self,
        target_key: str,
        mode: str,
        version: str | None = None,
    ) -> dict[str, Any]:
        target_type, target_id, canonical_key = _canonical_target_key(target_key)
        if mode not in ("none", "version", "all"):
            raise HubError("忽略模式无效。", code="INVALID_REQUEST", status_code=400)

        norm_version: str | None = None
        if mode == "version":
            if not isinstance(version, str) or not version.strip():
                raise HubError("忽略指定版本时必须提供版本号。", code="INVALID_REQUEST", status_code=400)
            norm_version = version.strip()
            if target_type == "hub":
                if _safe_compare_hub(norm_version, norm_version) != 0:
                    raise HubError("Hub 版本号格式无效。", code="INVALID_REQUEST", status_code=400)
            elif _safe_compare_semver(norm_version, norm_version) != 0:
                raise HubError("插件版本号格式无效。", code="INVALID_REQUEST", status_code=400)

        with self._lock:
            now = int(self.wall_clock())
            if mode == "none":
                removed = self._ignores.pop(canonical_key, None)
                if removed is not None:
                    self._persist_ignores_locked()
            elif mode == "all":
                self._ignores[canonical_key] = {"mode": "all", "ignoredAt": now}
                self._persist_ignores_locked()
            else:
                self._ignores[canonical_key] = {
                    "mode": "version",
                    "version": norm_version,
                    "ignoredAt": now,
                }
                self._persist_ignores_locked()

        log_utils.log_event(
            self._logger,
            logging.INFO,
            "update_ignore_changed",
            target=f"{target_type}:{target_id}" if target_type == "plugin" else "hub",
            mode=mode,
            version=norm_version,
            persist=True,
        )
        return self.snapshot(trigger_background_refresh=False)

    def on_plugin_uninstalled(self, plugin_id: str) -> None:
        if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
            return
        with self._lock:
            if self._ignores.pop(f"plugin:{plugin_id}", None) is not None:
                self._persist_ignores_locked()

    def on_plugin_installed(self, plugin_id: str, installed_version: str | None) -> None:
        if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
            return
        if not installed_version:
            return
        with self._lock:
            rule = self._ignores.get(f"plugin:{plugin_id}")
            if rule and rule.get("mode") == "version":
                cmp = _safe_compare_semver(str(installed_version).strip(), str(rule["version"]))
                if cmp is not None and cmp >= 0:
                    self._ignores.pop(f"plugin:{plugin_id}", None)
                    self._persist_ignores_locked()

    # ------------------------------------------------------------------
    # Unified snapshot & eligibility helpers
    # ------------------------------------------------------------------

    def _raw_catalog_packages(self, *, cached: bool = True) -> tuple[dict[str, dict[str, Any]], str | None, bool]:
        if self.online_catalog:
            doc, err = self.distribution.catalog(cached=cached)
            refreshing = bool(doc.get("sourcesRefreshing"))
        else:
            doc = self.installer.catalog_status()
            err = None
            refreshing = False
        by_id = {
            pkg["id"]: pkg
            for pkg in (doc.get("packages") or [])
            if isinstance(pkg, dict) and isinstance(pkg.get("id"), str)
        }
        return by_id, err, refreshing

    def _enabled_source_ids(self) -> set[str]:
        if not self.online_catalog:
            return {OFFICIAL}
        return {s.id for s in self.distribution.sources.list() if s.enabled}

    def _evaluate_plugin_eligibility(
        self,
        *,
        plugin_id: str,
        state: dict[str, Any],
        manifest: dict[str, Any],
        pkg: dict[str, Any] | None,
        enabled_sources: set[str],
        official_fp: str | None,
        target_hub_version: str | None = None,
    ) -> tuple[bool, str, bool]:
        """Return (eligible, ineligible_reason, suppressed)."""
        bound = self.installer.installed_source(state)
        if bound == "manual":
            return False, "此插件通过手动安装，请下载安装包手动更新。", False
        if not pkg:
            return False, "绑定软件源未提供此插件或已下架。", False
        if pkg.get("suppressUpdate") is True:
            return False, "该插件版本已暂停在线推送，请从 Release 手动下载。", True
        if self.online_catalog:
            if bound not in enabled_sources:
                return False, "绑定的软件源已停用或移除。", False
            if pkg.get("sourceId") != bound:
                return False, "插件软件源与已安装来源不匹配。", False
            if pkg.get("sourceIssue"):
                return False, str(pkg["sourceIssue"]), False

        installed_ver = str(manifest["version"])
        latest_ver = str(pkg.get("version") or installed_ver)
        cmp = _safe_compare_semver(latest_ver, installed_ver)
        if cmp is None or cmp <= 0:
            return False, "", False

        expected_fp = pkg.get("sourceFingerprint") or official_fp
        compat_manifest = {
            "id": plugin_id,
            "version": latest_ver,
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
                hub_version=target_hub_version or HUB_VERSION,
            )
        except HubError as exc:
            return False, str(exc), False

        if str(compat.get("status") or "").startswith("incompatible_"):
            return False, str(compat.get("message") or "数据格式不兼容，需手动处理。"), False
        return True, "", False

    def _build_hub_item(
        self,
        *,
        hub_raw: dict[str, Any],
        ignore_rule: dict[str, Any] | None,
    ) -> dict[str, Any]:
        latest = hub_raw.get("latestVersion")
        raw_status = str(hub_raw.get("status") or "idle")
        suppressed = bool(hub_raw.get("suppressed"))
        has_update = (
            raw_status == "available"
            and isinstance(latest, str)
            and (_safe_compare_hub(latest, HUB_VERSION) or 0) > 0
            and not suppressed
        )
        ignored = False
        effective_rule: dict[str, Any] | None = None
        if ignore_rule:
            if ignore_rule["mode"] == "all":
                effective_rule = copy.deepcopy(ignore_rule)
                ignored = True
            elif ignore_rule["mode"] == "version":
                if has_update and latest:
                    cmp = _safe_compare_hub(latest, str(ignore_rule["version"]))
                    if cmp is not None and cmp <= 0:
                        effective_rule = copy.deepcopy(ignore_rule)
                        ignored = True
                elif (_safe_compare_hub(HUB_VERSION, str(ignore_rule["version"])) or 0) < 0:
                    effective_rule = copy.deepcopy(ignore_rule)

        eligible = bool(has_update and not suppressed and hub_raw.get("manifestSha256"))
        ineligible_reason = ""
        if suppressed:
            ineligible_reason = "该 Hub 版本已暂停在线推送，请从 Release 手动下载。"
        elif has_update and not hub_raw.get("manifestSha256"):
            ineligible_reason = "请先重新检查更新以验证签名清单。"

        return {
            "targetKey": "hub",
            "id": "hub",
            "name": "Hub 本体",
            "currentVersion": HUB_VERSION,
            "latestVersion": latest,
            "status": raw_status,
            "message": str(hub_raw.get("message") or ""),
            "error": hub_raw.get("error"),
            "checkedAt": hub_raw.get("checkedAt"),
            "refreshing": bool(hub_raw.get("refreshing")),
            "hasUpdate": has_update,
            "ignored": ignored if has_update else (effective_rule is not None and effective_rule.get("mode") == "all"),
            "ignoreRule": effective_rule,
            "suppressed": suppressed,
            "autoUpdateAllowed": bool(hub_raw.get("autoUpdateAllowed", True)),
            "eligible": eligible,
            "ineligibleReason": ineligible_reason,
            "canCheck": True,
        }

    def snapshot(self, *, trigger_background_refresh: bool = False) -> dict[str, Any]:
        with self._lock:
            hub_perm_ignored = self._ignores.get("hub", {}).get("mode") == "all"

        hub_raw = self.hub_updater.cached_release_status(
            start_background_refresh=trigger_background_refresh,
            skip_refresh=hub_perm_ignored,
        )
        by_id, source_error, sources_refreshing = self._raw_catalog_packages(cached=True)
        enabled_sources = self._enabled_source_ids()
        managed = self.installer._load_valid_managed_states()
        official_fp = self.installer._key_fingerprint(self.installer.public_key)

        pruned = False
        with self._lock:
            if hub_raw.get("status") == "available" and hub_raw.get("latestVersion"):
                if self._prune_superseded_version_ignore_locked("hub", str(hub_raw["latestVersion"])):
                    pruned = True
            for pid, (_state, _manifest) in managed.items():
                pkg = by_id.get(pid)
                if pkg and pkg.get("version") and not pkg.get("suppressUpdate"):
                    if self._prune_superseded_version_ignore_locked(f"plugin:{pid}", str(pkg["version"])):
                        pruned = True
            if pruned:
                self._persist_ignores_locked()
            ignores_copy = copy.deepcopy(self._ignores)
            batch_copy = copy.deepcopy(self._batch)

        hub_item = self._build_hub_item(hub_raw=hub_raw, ignore_rule=ignores_copy.get("hub"))
        target_hub_ver = (
            hub_item["latestVersion"]
            if hub_item["hasUpdate"] and not hub_item["ignored"] and hub_item["eligible"]
            else None
        )

        plugins: list[dict[str, Any]] = []
        for pid in sorted(managed):
            state, manifest = managed[pid]
            pkg = by_id.get(pid)
            bound = self.installer.installed_source(state)
            installed_ver = str(manifest["version"])
            latest_ver = str(pkg["version"]) if pkg and pkg.get("version") else installed_ver
            suppressed = bool(pkg and pkg.get("suppressUpdate") is True)
            has_update = bool(
                pkg
                and not suppressed
                and bound != "manual"
                and (not self.online_catalog or pkg.get("sourceId") == bound)
                and (_safe_compare_semver(latest_ver, installed_ver) or 0) > 0
            )
            raw_rule = ignores_copy.get(f"plugin:{pid}")
            effective_rule: dict[str, Any] | None = None
            update_ignored = False
            if raw_rule:
                if raw_rule["mode"] == "all":
                    effective_rule = copy.deepcopy(raw_rule)
                    update_ignored = has_update
                elif raw_rule["mode"] == "version":
                    if has_update:
                        cmp = _safe_compare_semver(latest_ver, str(raw_rule["version"]))
                        if cmp is not None and cmp <= 0:
                            effective_rule = copy.deepcopy(raw_rule)
                            update_ignored = True
                    elif (_safe_compare_semver(installed_ver, str(raw_rule["version"])) or 0) < 0:
                        effective_rule = copy.deepcopy(raw_rule)

            eligible, ineligible_reason, suppressed_flag = self._evaluate_plugin_eligibility(
                plugin_id=pid,
                state=state,
                manifest=manifest,
                pkg=pkg,
                enabled_sources=enabled_sources,
                official_fp=official_fp,
                target_hub_version=target_hub_ver,
            )
            suppressed = suppressed or suppressed_flag
            requires_hub_upgrade = False
            if eligible and target_hub_ver and isinstance((pkg or {}).get("extension"), dict):
                min_hub = str(pkg["extension"].get("minHubVersion") or "").strip() if pkg else ""
                if min_hub and (_safe_compare_hub(HUB_VERSION, min_hub) or 0) < 0:
                    requires_hub_upgrade = True

            can_check = bool(bound != "manual" and (not self.online_catalog or bound in enabled_sources))
            source_name = (
                str(pkg.get("sourceName"))
                if pkg and pkg.get("sourceName")
                else str(state.get("sourceName") or ("内置第一方源" if bound == OFFICIAL else "手动安装"))
            )
            sig_status, _fp = self.installer.installed_signer(state)
            plugins.append(
                {
                    "targetKey": f"plugin:{pid}",
                    "id": pid,
                    "name": str(manifest.get("name") or pid),
                    "icon": f"icons/{pid}.png" if pkg and pkg.get("icon") else f"installed-icons/{pid}.png",
                    "categoryLabel": str(
                        (pkg or {}).get("categoryLabel") or manifest.get("category") or "插件"
                    ),
                    "installedVersion": installed_ver,
                    "latestVersion": latest_ver,
                    "sourceId": bound,
                    "sourceName": source_name,
                    "sourceIssue": (pkg or {}).get("sourceIssue"),
                    "signatureStatus": sig_status,
                    "hasUpdate": has_update,
                    "ignored": update_ignored if has_update else (effective_rule is not None and effective_rule["mode"] == "all"),
                    "ignoreRule": effective_rule,
                    "suppressed": suppressed,
                    "eligible": eligible if has_update else False,
                    "ineligibleReason": ineligible_reason if (has_update or bound == "manual" or suppressed or (pkg or {}).get("sourceIssue")) else "",
                    "requiresHubUpgrade": requires_hub_upgrade,
                    "canCheck": can_check,
                }
            )

        badge_count = (1 if hub_item["hasUpdate"] and not hub_item["ignored"] and hub_item["eligible"] else 0) + sum(
            1
            for item in plugins
            if item["hasUpdate"] and not item["ignored"] and item["eligible"]
        )
        source_checked_at = self.distribution.last_source_check_at() if self.online_catalog else None
        stamps = [
            int(ts)
            for ts in (hub_item.get("checkedAt"), source_checked_at)
            if isinstance(ts, (int, float)) and ts > 0
        ]
        last_checked_at = max(stamps) if stamps else None
        checking = bool(hub_item.get("refreshing") or sources_refreshing)
        if self.online_catalog and hasattr(self.distribution, "is_refreshing"):
            checking = checking or bool(self.distribution.is_refreshing())

        auto_status = None
        if self.auto_updater is not None:
            try:
                auto_status = self.auto_updater.status()
            except Exception:
                auto_status = None

        return {
            "checking": checking,
            "lastCheckedAt": last_checked_at,
            "badgeCount": badge_count,
            "sourceError": source_error,
            "hub": hub_item,
            "plugins": plugins,
            "batch": batch_copy,
            "auto": auto_status,
        }

    # ------------------------------------------------------------------
    # Unified check operations
    # ------------------------------------------------------------------

    def check_all(self) -> dict[str, Any]:
        with self._lock:
            hub_perm_ignored = self._ignores.get("hub", {}).get("mode") == "all"

        if not hub_perm_ignored:
            try:
                self.hub_updater.check()
            except SecurityBoundaryError:
                pass
            else:
                if self.auto_updater is not None:
                    try:
                        self.auto_updater.clear_pause("hub")
                    except OSError:
                        pass

        if self.online_catalog:
            managed = self.installer._load_valid_managed_states()
            installed_by_source: dict[str, list[str]] = {}
            for pid, (state, _manifest) in managed.items():
                bound = self.installer.installed_source(state)
                if bound and bound != "manual":
                    installed_by_source.setdefault(bound, []).append(pid)
            skip_sources: set[str] = set()
            for src_id, pids in installed_by_source.items():
                if src_id != OFFICIAL and pids and all(self.is_ignored(f"plugin:{pid}", None) for pid in pids):
                    skip_sources.add(src_id)
            self.distribution.refresh_all_enabled_sources(force=True, skip_source_ids=skip_sources)

        return self.snapshot(trigger_background_refresh=False)

    def check_target(
        self,
        target_key: str,
        *,
        clear_permanent_ignore: bool = False,
    ) -> dict[str, Any]:
        target_type, target_id, canonical_key = _canonical_target_key(target_key)
        with self._lock:
            rule = copy.deepcopy(self._ignores.get(canonical_key))
            if rule and rule.get("mode") == "all":
                if not clear_permanent_ignore:
                    raise HubError(
                        "当前已配置为永久忽略更新，需确认取消后再检查。",
                        code="PERMANENT_IGNORE_ACTIVE",
                        status_code=409,
                    )
                self._ignores.pop(canonical_key, None)
                self._persist_ignores_locked()
                rule = None

        if target_type == "hub":
            outcome: dict[str, Any]
            try:
                res = self.hub_updater.check()
            except SecurityBoundaryError as exc:
                outcome = {
                    "kind": "failed",
                    "targetKey": "hub",
                    "targetName": "Hub 本体",
                    "latestVersion": None,
                    "ignoredVersion": None,
                    "message": exc.message,
                }
            else:
                if self.auto_updater is not None:
                    try:
                        self.auto_updater.clear_pause("hub")
                    except OSError:
                        pass
                st = str(res.get("status") or "")
                latest = res.get("latestVersion")
                if st == "available" and latest:
                    if rule and rule.get("mode") == "version":
                        cmp = _safe_compare_hub(str(latest), str(rule["version"]))
                        if cmp is not None and cmp <= 0:
                            outcome = {
                                "kind": "ignored_version",
                                "targetKey": "hub",
                                "targetName": "Hub 本体",
                                "latestVersion": str(latest),
                                "ignoredVersion": str(rule["version"]),
                                "message": f"最新版本为 {latest}，已配置为忽略该版本",
                            }
                        else:
                            with self._lock:
                                if self._prune_superseded_version_ignore_locked("hub", str(latest)):
                                    self._persist_ignores_locked()
                            outcome = {
                                "kind": "update_available",
                                "targetKey": "hub",
                                "targetName": "Hub 本体",
                                "latestVersion": str(latest),
                                "ignoredVersion": None,
                                "message": f"Hub 发现新版本 {latest}",
                            }
                    else:
                        outcome = {
                            "kind": "update_available",
                            "targetKey": "hub",
                            "targetName": "Hub 本体",
                            "latestVersion": str(latest),
                            "ignoredVersion": None,
                            "message": f"Hub 发现新版本 {latest}",
                        }
                elif st == "no_release":
                    outcome = {
                        "kind": "no_release",
                        "targetKey": "hub",
                        "targetName": "Hub 本体",
                        "latestVersion": None,
                        "ignoredVersion": None,
                        "message": "暂无可获取的公开稳定版。",
                    }
                elif st == "installing":
                    outcome = {
                        "kind": "installing",
                        "targetKey": "hub",
                        "targetName": "Hub 本体",
                        "latestVersion": str(latest) if latest else None,
                        "ignoredVersion": None,
                        "message": str(res.get("message") or "Hub 更新正在进行中"),
                    }
                else:
                    outcome = {
                        "kind": "up_to_date",
                        "targetKey": "hub",
                        "targetName": "Hub 本体",
                        "latestVersion": str(latest) if latest else HUB_VERSION,
                        "ignoredVersion": None,
                        "message": "Hub 已是最新版本",
                    }
            return {
                "checkOutcome": outcome,
                **self.snapshot(trigger_background_refresh=False),
            }

        # Plugin single check
        managed = self.installer._load_valid_managed_states()
        entry = managed.get(target_id)
        if not entry:
            raise HubError("未找到已安装的受管插件。", code="PLUGIN_NOT_FOUND", status_code=404)
        state, manifest = entry
        name = str(manifest.get("name") or target_id)
        installed_ver = str(manifest["version"])
        bound = self.installer.installed_source(state)
        if bound == "manual":
            return {
                "checkOutcome": {
                    "kind": "manual_only",
                    "targetKey": canonical_key,
                    "targetName": name,
                    "latestVersion": None,
                    "ignoredVersion": None,
                    "message": "此插件通过手动安装，暂不支持在线检查更新",
                },
                **self.snapshot(trigger_background_refresh=False),
            }

        refresh_err: str | None = None
        if self.online_catalog:
            try:
                _doc, err = self.distribution.refresh_source_by_id(bound, force=True)
            except HubError as exc:
                if exc.code == "SOURCE_UNAVAILABLE":
                    return {
                        "checkOutcome": {
                            "kind": "source_unavailable",
                            "targetKey": canonical_key,
                            "targetName": name,
                            "latestVersion": None,
                            "ignoredVersion": None,
                            "message": str(exc),
                        },
                        **self.snapshot(trigger_background_refresh=False),
                    }
                refresh_err = str(exc)
            else:
                if err:
                    refresh_err = str(err)

        if refresh_err:
            return {
                "checkOutcome": {
                    "kind": "failed",
                    "targetKey": canonical_key,
                    "targetName": name,
                    "latestVersion": None,
                    "ignoredVersion": None,
                    "message": refresh_err,
                },
                **self.snapshot(trigger_background_refresh=False),
            }

        by_id, _err, _refreshing = self._raw_catalog_packages(cached=True)
        pkg = by_id.get(target_id)
        if not pkg or (self.online_catalog and pkg.get("sourceId") != bound):
            outcome = {
                "kind": "source_unavailable",
                "targetKey": canonical_key,
                "targetName": name,
                "latestVersion": None,
                "ignoredVersion": None,
                "message": "绑定软件源未提供此插件或已下架",
            }
        elif pkg.get("suppressUpdate") is True:
            outcome = {
                "kind": "suppressed",
                "targetKey": canonical_key,
                "targetName": name,
                "latestVersion": str(pkg.get("version") or installed_ver),
                "ignoredVersion": None,
                "message": "该插件版本已暂停在线推送，请从 Release 手动下载",
            }
        else:
            latest = str(pkg["version"])
            if (_safe_compare_semver(latest, installed_ver) or 0) > 0:
                if rule and rule.get("mode") == "version":
                    cmp = _safe_compare_semver(latest, str(rule["version"]))
                    if cmp is not None and cmp <= 0:
                        outcome = {
                            "kind": "ignored_version",
                            "targetKey": canonical_key,
                            "targetName": name,
                            "latestVersion": latest,
                            "ignoredVersion": str(rule["version"]),
                            "message": f"最新版本为 {latest}，已配置为忽略该版本",
                        }
                    else:
                        with self._lock:
                            if self._prune_superseded_version_ignore_locked(canonical_key, latest):
                                self._persist_ignores_locked()
                        outcome = {
                            "kind": "update_available",
                            "targetKey": canonical_key,
                            "targetName": name,
                            "latestVersion": latest,
                            "ignoredVersion": None,
                            "message": f"{name} 发现新版本 {latest}",
                        }
                else:
                    outcome = {
                        "kind": "update_available",
                        "targetKey": canonical_key,
                        "targetName": name,
                        "latestVersion": latest,
                        "ignoredVersion": None,
                        "message": f"{name} 发现新版本 {latest}",
                    }
            else:
                outcome = {
                    "kind": "up_to_date",
                    "targetKey": canonical_key,
                    "targetName": name,
                    "latestVersion": latest,
                    "ignoredVersion": None,
                    "message": f"{name} 已是最新版本",
                }
        return {
            "checkOutcome": outcome,
            **self.snapshot(trigger_background_refresh=False),
        }

    # ------------------------------------------------------------------
    # Batch update queue & cross-restart continuation
    # ------------------------------------------------------------------

    @staticmethod
    def _hub_version() -> str:
        return HUB_VERSION

    has_active_batch = has_active_batch_impl
    _batch_notification_id = _batch_notification_id_impl
    _push_batch_notification = _push_batch_notification_impl
    start_batch = start_batch_impl
    _current_batch_copy = _current_batch_copy_impl
    _fail_hub_batch = _fail_hub_batch_impl
    _start_hub_watch = _start_hub_watch_impl
    _start_plugin_queue_thread = _start_plugin_queue_thread_impl
    _finalize_plugin_queue = _finalize_plugin_queue_impl
    _run_plugin_queue = _run_plugin_queue_impl
    cancel_batch = cancel_batch_impl
    reconcile_on_boot = reconcile_on_boot_impl

    def stop(self) -> None:
        self._stop_event.set()
        for t in (self._hub_watch_thread, self._worker_thread):
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=2.0)
        if hasattr(self.hub_updater, "stop_background_refresh"):
            try:
                self.hub_updater.stop_background_refresh()
            except Exception:
                pass
