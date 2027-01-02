"""Unified update coordination: TTL-backed status, ignore rules, and resumable batch updates."""

from __future__ import annotations

import copy
import logging
import secrets
import threading
import time
from pathlib import Path
from typing import Any
from collections.abc import Callable

from shared.plugin_runtime import log_utils
from .installer import HubError
from .manifest import PLUGIN_ID_RE, compare_semver
from .market_sources import OFFICIAL
from shared.plugin_runtime.operations import OperationConflictError
from shared.plugin_runtime.security import SecurityBoundaryError, atomic_write_private_json, ensure_private_dir, read_private_json
from .version import HUB_VERSION, parse_version

IGNORES_FILENAME = "update-ignores.json"
BATCH_FILENAME = "batch-update.json"
ACTIVE_BATCH_STATUSES = frozenset({"running", "waiting_hub_restart"})
TERMINAL_BATCH_STATUSES = frozenset({"completed", "cancelled", "failed"})
HUB_WATCH_INTERVAL_SEC = 1.5
MAX_BATCH_TARGETS = 64


def _validate_target_key(target_key: str) -> tuple[str, str]:
    """Validate and parse target key into (target_type, target_id)."""
    if not isinstance(target_key, str):
        raise HubError("更新目标标识无效。", code="INVALID_REQUEST", status_code=400)
    cleaned = target_key.strip()
    if cleaned == "hub":
        return "hub", "hub"
    if cleaned.startswith("plugin:"):
        pid = cleaned.removeprefix("plugin:")
        if PLUGIN_ID_RE.fullmatch(pid):
            return "plugin", pid
    raise HubError("更新目标标识无效。", code="INVALID_REQUEST", status_code=400)


def _canonical_target_key(target_key: str) -> tuple[str, str, str]:
    """Validate target key and return (target_type, target_id, canonical_key)."""
    target_type, target_id = _validate_target_key(target_key)
    canonical_key = "hub" if target_type == "hub" else f"plugin:{target_id}"
    return target_type, target_id, canonical_key


def _safe_compare_semver(left: str, right: str) -> int | None:
    try:
        return compare_semver(left, right)
    except ValueError:
        return None


def _safe_compare_hub(left: str, right: str) -> int | None:
    try:
        lv = parse_version(left)
        rv = parse_version(right)
        return -1 if lv < rv else (1 if lv > rv else 0)
    except ValueError:
        return None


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

    def has_active_batch(self) -> bool:
        with self._lock:
            return bool(self._batch and self._batch.get("status") in ACTIVE_BATCH_STATUSES)

    def _batch_notification_id(self, batch_id: str) -> str:
        return f"hub:batch-update:{batch_id}"

    def _push_batch_notification(self, batch: dict[str, Any] | None) -> None:
        if self.notification_center is None or batch is None:
            return
        batch_id = str(batch["batchId"])
        items: list[dict[str, Any]] = batch.get("items") or []
        total = len(items)
        done_count = sum(1 for it in items if it.get("status") == "succeeded")
        failed_count = sum(1 for it in items if it.get("status") in ("failed", "interrupted"))
        cancelled_count = sum(1 for it in items if it.get("status") == "cancelled")
        skipped_count = sum(1 for it in items if it.get("status") == "skipped")
        b_status = str(batch.get("status") or "running")
        active_item = next(
            (it for it in items if it.get("status") in ("running", "waiting_restart")),
            None,
        )

        if b_status in ACTIVE_BATCH_STATUSES:
            notif_status = "running"
            if b_status == "waiting_hub_restart":
                title = f"批量更新（{done_count + 1}/{total}）：Hub 本体"
                stage = "正在更新 Hub 本体"
                remaining = sum(1 for it in items if it.get("status") == "queued")
                detail = (
                    f"升级期间面板会短暂重连，重启后自动续跑剩余 {remaining} 款插件。"
                    if remaining > 0
                    else "升级期间面板会短暂重连，完成后自动恢复。"
                )
                progress_mode = "indeterminate"
                percent: float | None = None
            elif active_item is not None:
                idx = items.index(active_item) + 1
                name = str(active_item.get("name") or active_item.get("targetId"))
                title = f"批量更新（{idx}/{total}）：{name}"
                stage = str(active_item.get("stage") or "正在更新")
                detail = str(active_item.get("detail") or "")
                item_pct = active_item.get("percent")
                if isinstance(item_pct, (int, float)) and not isinstance(item_pct, bool):
                    overall = ((done_count + failed_count + max(0.0, min(100.0, float(item_pct))) / 100.0) / max(1, total)) * 100.0
                    progress_mode = "determinate"
                    percent = round(min(99.0, overall), 1)
                else:
                    overall = ((done_count + failed_count) / max(1, total)) * 100.0
                    if overall > 0:
                        progress_mode = "determinate"
                        percent = round(min(99.0, overall), 1)
                    else:
                        progress_mode = "indeterminate"
                        percent = None
            else:
                title = f"批量更新（{done_count}/{total}）"
                stage = "准备更新队列"
                detail = ""
                progress_mode = "indeterminate"
                percent = None

            action_kind = "hub_cancel_batch_update" if not batch.get("cancelRequested") else None
            action_target = batch_id if action_kind else None
            error = None
        else:
            progress_mode = "indeterminate"
            percent = None
            action_kind = None
            action_target = None
            has_interrupted = any(it.get("status") == "interrupted" for it in items)
            if has_interrupted:
                notif_status = "interrupted"
                title = f"批量更新已中断（成功 {done_count}/{total}）"
                stage = "服务重启中断"
                detail = "请刷新确认当前插件状态后按需重试。"
                error = "服务重启导致批量更新中断"
                action_kind = "hub_open_update_center"
                action_target = batch_id
            elif failed_count > 0:
                notif_status = "failed"
                title = f"批量更新完成（成功 {done_count}，失败 {failed_count}）"
                parts = [f"成功 {done_count} 项", f"失败 {failed_count} 项"]
                if skipped_count:
                    parts.append(f"跳过 {skipped_count} 项")
                if cancelled_count:
                    parts.append(f"取消 {cancelled_count} 项")
                stage = "部分更新未完成"
                detail = "；".join(parts)
                first_err = next((it.get("error") for it in items if it.get("error")), None)
                error = str(first_err) if first_err else detail
                action_kind = "hub_open_update_center"
                action_target = batch_id
            elif b_status == "cancelled":
                notif_status = "succeeded"
                title = f"批量更新已取消（成功 {done_count}，已取消 {cancelled_count}）"
                stage = "已取消剩余更新"
                detail = f"已安全完成 {done_count} 项，已取消 {cancelled_count} 项。"
                error = None
            else:
                notif_status = "succeeded"
                title = f"批量更新已完成（共 {done_count} 项）"
                stage = "已完成"
                detail = f"全部 {done_count} 项组件已更新至目标版本。"
                error = None

        payload: dict[str, Any] = {
            "id": self._batch_notification_id(batch_id),
            "ownerLabel": "插件中心",
            "title": title,
            "status": notif_status,
            "stage": stage,
            "progressMode": progress_mode,
            "percent": percent,
            "detail": detail,
            "error": error,
            "actionKind": action_kind,
            "actionTarget": action_target,
            "testId": "hub-batch-update-notification",
        }
        try:
            self.notification_center.upsert_hub_notification(payload)
        except Exception:
            pass

    def start_batch(self, targets: list[str]) -> dict[str, Any]:
        if not isinstance(targets, list) or not targets:
            raise HubError("请至少选择一项要更新的组件。", code="INVALID_REQUEST", status_code=400)
        if len(targets) > MAX_BATCH_TARGETS:
            raise HubError("单次批量更新目标数量超出上限。", code="INVALID_REQUEST", status_code=400)

        deduped: list[str] = []
        seen: set[str] = set()
        for raw in targets:
            if not isinstance(raw, str):
                raise HubError("批量更新目标格式无效。", code="INVALID_REQUEST", status_code=400)
            key = raw.strip()
            _validate_target_key(key)
            if key not in seen:
                seen.add(key)
                deduped.append(key)

        with self._lock:
            if self._batch and self._batch.get("status") in ACTIVE_BATCH_STATUSES:
                raise HubError("已有批量更新任务正在进行中。", code="OPERATION_IN_PROGRESS", status_code=409)

        # Check active host lifecycle operations or Hub update in progress.
        active_ops = [
            op for op in self.operation_coordinator.list_operations()
            if isinstance(op, dict) and op.get("operationStatus") in ("queued", "running")
        ]
        if active_ops:
            raise HubError("存在冲突的插件操作正在进行，请等待当前任务完成。", code="OPERATION_IN_PROGRESS", status_code=409)
        try:
            if self.hub_updater.status().get("status") == "installing":
                raise HubError("Hub 更新正在进行中。", code="OPERATION_IN_PROGRESS", status_code=409)
        except SecurityBoundaryError as exc:
            raise HubError(exc.message, code=exc.code, status_code=exc.status) from exc

        snap = self.snapshot(trigger_background_refresh=False)
        hub_item = snap["hub"]
        plugins_by_key = {p["targetKey"]: p for p in snap["plugins"]}

        includes_hub = "hub" in seen
        hub_target_ver: str | None = None
        hub_manifest_sha: str | None = None
        if includes_hub:
            if not hub_item["hasUpdate"] or hub_item["ignored"] or not hub_item["eligible"]:
                reason = hub_item.get("ineligibleReason") or (
                    "Hub 更新已被忽略。" if hub_item["ignored"] else "当前没有可安装的 Hub 更新。"
                )
                raise HubError(reason, code="UPDATE_NOT_ELIGIBLE", status_code=409)
            hub_raw = self.hub_updater.cached_release_status(start_background_refresh=False, skip_refresh=True)
            hub_manifest_sha = hub_raw.get("manifestSha256")
            hub_target_ver = hub_raw.get("latestVersion")
            if not hub_manifest_sha or not hub_target_ver:
                raise HubError("请先重新检查 Hub 更新后再发起批量更新。", code="UPDATE_CHECK_REQUIRED", status_code=409)

        ordered_items: list[dict[str, Any]] = []
        if includes_hub and hub_target_ver:
            ordered_items.append(
                {
                    "targetKey": "hub",
                    "targetType": "hub",
                    "targetId": "hub",
                    "name": "Hub 本体",
                    "sourceId": OFFICIAL,
                    "sourceName": "内置第一方源",
                    "fromVersion": HUB_VERSION,
                    "toVersion": str(hub_target_ver),
                    "status": "queued",
                    "stage": "等待更新",
                    "detail": "",
                    "percent": None,
                    "progressMode": "indeterminate",
                    "errorCode": None,
                    "error": None,
                    "operationId": None,
                }
            )

        for key in deduped:
            if key == "hub":
                continue
            p_item = plugins_by_key.get(key)
            if not p_item:
                raise HubError(f"未找到可更新插件：{key}", code="PLUGIN_NOT_FOUND", status_code=404)
            if not p_item["hasUpdate"] or p_item["ignored"] or not p_item["eligible"]:
                reason = p_item.get("ineligibleReason") or (
                    f"插件「{p_item['name']}」的更新已被忽略。"
                    if p_item["ignored"]
                    else f"插件「{p_item['name']}」当前没有可用更新。"
                )
                raise HubError(reason, code="UPDATE_NOT_ELIGIBLE", status_code=409)
            if p_item.get("requiresHubUpgrade") and not includes_hub:
                raise HubError(
                    f"插件「{p_item['name']}」需要新版 Hub（{hub_item.get('latestVersion') or ''}），请一并勾选 Hub 更新。",
                    code="PLUGIN_INCOMPATIBLE",
                    status_code=409,
                )
            ordered_items.append(
                {
                    "targetKey": key,
                    "targetType": "plugin",
                    "targetId": p_item["id"],
                    "name": p_item["name"],
                    "sourceId": p_item["sourceId"],
                    "sourceName": p_item["sourceName"],
                    "fromVersion": p_item["installedVersion"],
                    "toVersion": p_item["latestVersion"],
                    "status": "queued",
                    "stage": "排队中",
                    "detail": "",
                    "percent": None,
                    "progressMode": "indeterminate",
                    "errorCode": None,
                    "error": None,
                    "operationId": None,
                }
            )

        now = int(self.wall_clock())
        batch_id = f"batch-{secrets.token_hex(6)}"
        batch: dict[str, Any] = {
            "batchId": batch_id,
            "status": "waiting_hub_restart" if includes_hub else "running",
            "createdAt": now,
            "updatedAt": now,
            "finishedAt": None,
            "cancelRequested": False,
            "currentTarget": ordered_items[0]["targetKey"],
            "hubFromVersion": HUB_VERSION if includes_hub else None,
            "hubTargetVersion": str(hub_target_ver) if includes_hub and hub_target_ver else None,
            "items": ordered_items,
        }
        with self._lock:
            if self._batch and self._batch.get("status") in ACTIVE_BATCH_STATUSES:
                raise HubError("已有批量更新任务正在进行中。", code="OPERATION_IN_PROGRESS", status_code=409)
            self._batch = batch
            if includes_hub:
                ordered_items[0]["status"] = "running"
                ordered_items[0]["stage"] = "正在启动 Hub 更新服务"
            self._persist_batch_locked()
            batch_snapshot = copy.deepcopy(self._batch)

        self._push_batch_notification(batch_snapshot)

        if includes_hub and hub_target_ver and hub_manifest_sha:
            if self.auto_updater is not None:
                try:
                    self.auto_updater.clear_pause("hub")
                except Exception:
                    pass
            try:
                self.hub_updater.install_for_batch(str(hub_target_ver), str(hub_manifest_sha))
            except SecurityBoundaryError as exc:
                self._fail_hub_batch(batch_id, exc.message, error_code=exc.code)
                raise HubError(exc.message, code=exc.code, status_code=exc.status) from exc
            self._start_hub_watch(batch_id)
        else:
            self._start_plugin_queue_thread(batch_id)

        return {
            "batch": self._current_batch_copy(),
            **self.snapshot(trigger_background_refresh=False),
        }

    def _current_batch_copy(self) -> dict[str, Any] | None:
        with self._lock:
            return copy.deepcopy(self._batch)

    def _fail_hub_batch(self, batch_id: str, message: str, *, error_code: str = "UPDATE_FAILED") -> None:
        now = int(self.wall_clock())
        with self._lock:
            batch = self._batch
            if not batch or batch.get("batchId") != batch_id:
                return
            for item in batch["items"]:
                if item["targetType"] == "hub":
                    item["status"] = "failed"
                    item["stage"] = "更新失败"
                    item["detail"] = message
                    item["errorCode"] = error_code
                    item["error"] = message
                elif item["status"] == "queued":
                    item["status"] = "skipped"
                    item["stage"] = "已跳过"
                    item["detail"] = "Hub 更新失败，已中止后续插件更新"
                    item["error"] = "Hub 更新失败，已中止后续插件更新"
            batch["status"] = "failed"
            batch["currentTarget"] = None
            batch["updatedAt"] = now
            batch["finishedAt"] = now
            self._persist_batch_locked()
            snap = copy.deepcopy(batch)
        self._push_batch_notification(snap)

    def _start_hub_watch(self, batch_id: str) -> None:
        with self._lock:
            if (
                self._hub_watch_thread is not None
                and self._hub_watch_thread.is_alive()
                and self._hub_watch_batch_id == batch_id
            ):
                return

            def _watch() -> None:
                while not self._stop_event.wait(self._hub_watch_interval_sec):
                    with self._lock:
                        batch = self._batch
                        if (
                            not batch
                            or batch.get("batchId") != batch_id
                            or batch.get("status") != "waiting_hub_restart"
                        ):
                            return
                    try:
                        st = self.hub_updater.status()
                    except SecurityBoundaryError:
                        continue
                    cur_status = str(st.get("status") or "")
                    if cur_status == "failed":
                        self._fail_hub_batch(
                            batch_id,
                            str(st.get("message") or "Hub 更新失败，已中止后续插件更新"),
                        )
                        return
                    if cur_status == "succeeded":
                        # If the running process wasn't restarted yet (e.g. unit test), let boot reconciliation handle it.
                        return

            t = threading.Thread(target=_watch, name=f"hub-batch-watch-{batch_id[-6:]}", daemon=True)
            self._hub_watch_batch_id = batch_id
            self._hub_watch_thread = t
            t.start()

    def _start_plugin_queue_thread(self, batch_id: str) -> None:
        with self._lock:
            if (
                self._worker_thread is not None
                and self._worker_thread.is_alive()
                and self._worker_batch_id == batch_id
            ):
                return
            t = threading.Thread(
                target=self._run_plugin_queue,
                args=(batch_id,),
                name=f"hub-batch-{batch_id[-6:]}",
                daemon=True,
            )
            self._worker_batch_id = batch_id
            self._worker_thread = t
            t.start()

    def _finalize_plugin_queue(self, batch_id: str) -> None:
        now = int(self.wall_clock())
        with self._lock:
            batch = self._batch
            if not batch or batch.get("batchId") != batch_id:
                return
            items = batch["items"]
            has_cancelled = any(it.get("status") == "cancelled" for it in items)
            has_failed = any(it.get("status") in ("failed", "interrupted") for it in items)
            has_succeeded = any(it.get("status") == "succeeded" for it in items)
            if has_cancelled:
                batch["status"] = "cancelled"
            elif has_failed and not has_succeeded:
                batch["status"] = "failed"
            else:
                batch["status"] = "completed"
            batch["currentTarget"] = None
            batch["updatedAt"] = now
            batch["finishedAt"] = now
            self._persist_batch_locked()
            snap = copy.deepcopy(batch)
        self._push_batch_notification(snap)

    def _run_plugin_queue(self, batch_id: str) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                batch = self._batch
                if not batch or batch.get("batchId") != batch_id or batch.get("status") != "running":
                    return
                if batch.get("cancelRequested"):
                    for it in batch["items"]:
                        if it.get("status") == "queued":
                            it["status"] = "cancelled"
                            it["stage"] = "已取消"
                            it["detail"] = "用户取消了剩余更新"
                    break
                next_item = next((it for it in batch["items"] if it.get("status") == "queued"), None)
                if next_item is None:
                    break
                pid = str(next_item["targetId"])
                name = str(next_item["name"])
                source_id = str(next_item["sourceId"])
                target_ver = str(next_item["toVersion"])
                now = int(self.wall_clock())
                next_item["status"] = "running"
                next_item["stage"] = "准备下载" if self.online_catalog else "正在安装"
                next_item["detail"] = ""
                next_item["percent"] = 0.0 if self.online_catalog else None
                next_item["progressMode"] = "determinate" if self.online_catalog else "indeterminate"
                batch["currentTarget"] = next_item["targetKey"]
                batch["updatedAt"] = now
                self._persist_batch_locked()
                snap = copy.deepcopy(batch)

            self._push_batch_notification(snap)

            def _progress_cb(
                op_id: str,
                *,
                stage: str | None = None,
                progress_mode: str | None = None,
                percent: float | None = None,
                detail: str | None = None,
                _pid: str = pid,
            ) -> None:
                self.operation_coordinator.update_progress(
                    op_id,
                    stage=stage,
                    progress_mode=progress_mode,
                    percent=percent,
                    detail=detail,
                )
                with self._lock:
                    cur_batch = self._batch
                    if not cur_batch or cur_batch.get("batchId") != batch_id:
                        return
                    cur_item = next(
                        (it for it in cur_batch["items"] if it.get("targetKey") == f"plugin:{_pid}"),
                        None,
                    )
                    if cur_item is None or cur_item.get("status") != "running":
                        return
                    if op_id:
                        cur_item["operationId"] = op_id
                    if stage is not None:
                        stage_map = {
                            "queued": "排队中",
                            "downloading": "正在下载",
                            "installing": "正在安装",
                        }
                        cur_item["stage"] = stage_map.get(stage, stage)
                    if progress_mode is not None:
                        cur_item["progressMode"] = progress_mode
                    if progress_mode == "indeterminate":
                        cur_item["percent"] = None
                    elif percent is not None:
                        cur_item["percent"] = round(max(0.0, min(100.0, float(percent))), 1)
                    if detail is not None:
                        cur_item["detail"] = detail
                    cur_batch["updatedAt"] = int(self.wall_clock())
                    notif_snap = copy.deepcopy(cur_batch)
                self._push_batch_notification(notif_snap)

            def _runner(
                op_id: str,
                *,
                _pid: str = pid,
                _src: str = source_id,
            ) -> dict[str, Any]:
                with self._lock:
                    cur_batch = self._batch
                    if cur_batch and cur_batch.get("batchId") == batch_id:
                        cur_item = next(
                            (it for it in cur_batch["items"] if it.get("targetKey") == f"plugin:{_pid}"),
                            None,
                        )
                        if cur_item is not None:
                            cur_item["operationId"] = op_id
                with self._acquire_deploy_lock():
                    if self.online_catalog:
                        return self.distribution.install_online(
                            _pid,
                            clean_mode="none",
                            source_id=_src,
                            operation_id=op_id,
                            progress=_progress_cb,
                        )
                    return self.installer.install(_pid, clean_mode="none")

            try:
                _status_code, op_res = self.operation_coordinator.run_operation(
                    kind="plugin_install",
                    target=pid,
                    resource_key=f"plugin:{pid}",
                    lock_scopes=[f"plugin:{pid}", "host:lifecycle"],
                    title=f"批量更新插件 {name}",
                    initial_stage="queued" if self.online_catalog else "installing",
                    runner_fn=_runner,
                    wait_timeout_sec=None,
                    suppress_notification=True,
                )
            except (HubError, SecurityBoundaryError) as exc:
                err_code = str(getattr(exc, "code", None) or "PLUGIN_INSTALL_FAILED")
                if err_code == "INSTALL_CANCELLED":
                    with self._lock:
                        cur_batch = self._batch
                        if cur_batch and cur_batch.get("batchId") == batch_id:
                            for it in cur_batch["items"]:
                                if it.get("targetKey") == f"plugin:{pid}":
                                    it["status"] = "cancelled"
                                    it["stage"] = "已取消"
                                    it["detail"] = "已取消下载"
                                    it["percent"] = None
                                    it["progressMode"] = "indeterminate"
                                    it["operationId"] = None
                                elif it.get("status") == "queued":
                                    it["status"] = "cancelled"
                                    it["stage"] = "已取消"
                                    it["detail"] = "用户取消了剩余更新"
                            cur_batch["updatedAt"] = int(self.wall_clock())
                            self._persist_batch_locked()
                    break
                with self._lock:
                    cur_batch = self._batch
                    if cur_batch and cur_batch.get("batchId") == batch_id:
                        cur_item = next(
                            (it for it in cur_batch["items"] if it.get("targetKey") == f"plugin:{pid}"),
                            None,
                        )
                        if cur_item is not None:
                            cur_item["status"] = "failed"
                            cur_item["stage"] = "更新失败"
                            cur_item["detail"] = str(exc)
                            cur_item["errorCode"] = err_code
                            cur_item["error"] = str(exc)
                            cur_item["percent"] = None
                            cur_item["progressMode"] = "indeterminate"
                            cur_item["operationId"] = None
                        cur_batch["updatedAt"] = int(self.wall_clock())
                        self._persist_batch_locked()
                        snap = copy.deepcopy(cur_batch)
                    else:
                        snap = None
                self._push_batch_notification(snap)
            except OperationConflictError as exc:
                with self._lock:
                    cur_batch = self._batch
                    if cur_batch and cur_batch.get("batchId") == batch_id:
                        cur_item = next(
                            (it for it in cur_batch["items"] if it.get("targetKey") == f"plugin:{pid}"),
                            None,
                        )
                        if cur_item is not None:
                            cur_item["status"] = "failed"
                            cur_item["stage"] = "更新失败"
                            cur_item["detail"] = exc.message
                            cur_item["errorCode"] = exc.code
                            cur_item["error"] = exc.message
                            cur_item["percent"] = None
                            cur_item["progressMode"] = "indeterminate"
                            cur_item["operationId"] = None
                        cur_batch["updatedAt"] = int(self.wall_clock())
                        self._persist_batch_locked()
                        snap = copy.deepcopy(cur_batch)
                    else:
                        snap = None
                self._push_batch_notification(snap)
            except Exception as exc:
                with self._lock:
                    cur_batch = self._batch
                    if cur_batch and cur_batch.get("batchId") == batch_id:
                        cur_item = next(
                            (it for it in cur_batch["items"] if it.get("targetKey") == f"plugin:{pid}"),
                            None,
                        )
                        if cur_item is not None:
                            msg = str(exc) or "插件更新失败"
                            cur_item["status"] = "failed"
                            cur_item["stage"] = "更新失败"
                            cur_item["detail"] = msg
                            cur_item["errorCode"] = "PLUGIN_INSTALL_FAILED"
                            cur_item["error"] = msg
                            cur_item["percent"] = None
                            cur_item["progressMode"] = "indeterminate"
                            cur_item["operationId"] = None
                        cur_batch["updatedAt"] = int(self.wall_clock())
                        self._persist_batch_locked()
                        snap = copy.deepcopy(cur_batch)
                    else:
                        snap = None
                self._push_batch_notification(snap)
            else:
                raw_ver = op_res.get("version") if isinstance(op_res, dict) else None
                installed_ver = raw_ver.strip() if isinstance(raw_ver, str) and raw_ver.strip() else target_ver
                if self.auto_updater is not None:
                    try:
                        self.auto_updater.clear_pause(f"plugin:{pid}")
                    except Exception:
                        pass
                self.on_plugin_installed(pid, installed_ver)
                with self._lock:
                    cur_batch = self._batch
                    if cur_batch and cur_batch.get("batchId") == batch_id:
                        cur_item = next(
                            (it for it in cur_batch["items"] if it.get("targetKey") == f"plugin:{pid}"),
                            None,
                        )
                        if cur_item is not None:
                            cur_item["status"] = "succeeded"
                            cur_item["stage"] = "已完成"
                            cur_item["toVersion"] = installed_ver
                            cur_item["detail"] = f"已更新至 {installed_ver}"
                            cur_item["percent"] = 100.0
                            cur_item["progressMode"] = "determinate"
                            cur_item["operationId"] = None
                        cur_batch["updatedAt"] = int(self.wall_clock())
                        self._persist_batch_locked()
                        snap = copy.deepcopy(cur_batch)
                    else:
                        snap = None
                self._push_batch_notification(snap)

        if not self._stop_event.is_set():
            self._finalize_plugin_queue(batch_id)

    def cancel_batch(self) -> dict[str, Any]:
        active_op_id: str | None = None
        with self._lock:
            batch = self._batch
            if not batch or batch.get("status") not in ACTIVE_BATCH_STATUSES:
                return {
                    "batch": copy.deepcopy(batch),
                    **self.snapshot(trigger_background_refresh=False),
                }
            batch["cancelRequested"] = True
            for it in batch["items"]:
                if it.get("status") == "queued":
                    it["status"] = "cancelled"
                    it["stage"] = "已取消"
                    it["detail"] = "用户取消了剩余更新"
                elif it.get("status") == "running" and it.get("targetType") == "plugin":
                    op_id = it.get("operationId")
                    if isinstance(op_id, str) and op_id:
                        active_op_id = op_id
            batch["updatedAt"] = int(self.wall_clock())
            self._persist_batch_locked()
            snap = copy.deepcopy(batch)

        if active_op_id and self.online_catalog:
            try:
                self.distribution.cancel(active_op_id)
            except HubError:
                # Already past download phase; let current plugin finish safely.
                pass

        self._push_batch_notification(snap)
        return {
            "batch": self._current_batch_copy(),
            **self.snapshot(trigger_background_refresh=False),
        }

    def reconcile_on_boot(self) -> None:
        """Resume queued plugin updates after a Hub upgrade restart, or mark aborted batches."""
        with self._lock:
            batch = self._batch
            if not batch:
                return
            b_status = str(batch.get("status") or "")
            if b_status not in ACTIVE_BATCH_STATUSES:
                return
            batch_id = str(batch["batchId"])

        if b_status == "waiting_hub_restart":
            target_hub_ver = str(batch.get("hubTargetVersion") or "")
            cmp = _safe_compare_hub(HUB_VERSION, target_hub_ver) if target_hub_ver else 0
            if cmp is not None and cmp >= 0:
                now = int(self.wall_clock())
                resume_queue = False
                with self._lock:
                    cur = self._batch
                    if not cur or cur.get("batchId") != batch_id:
                        return
                    for it in cur["items"]:
                        if it.get("targetType") == "hub":
                            it["status"] = "succeeded"
                            it["stage"] = "已完成"
                            it["detail"] = f"已更新至 {HUB_VERSION}"
                    has_queued = any(it.get("status") == "queued" for it in cur["items"])
                    if has_queued and not cur.get("cancelRequested"):
                        cur["status"] = "running"
                        cur["updatedAt"] = now
                        resume_queue = True
                    else:
                        if cur.get("cancelRequested"):
                            for it in cur["items"]:
                                if it.get("status") == "queued":
                                    it["status"] = "cancelled"
                                    it["stage"] = "已取消"
                                    it["detail"] = "用户取消了剩余更新"
                        has_cancelled = any(it.get("status") == "cancelled" for it in cur["items"])
                        cur["status"] = "cancelled" if has_cancelled else "completed"
                        cur["currentTarget"] = None
                        cur["updatedAt"] = now
                        cur["finishedAt"] = now
                    self._persist_batch_locked()
                    snap = copy.deepcopy(cur)
                self._push_batch_notification(snap)
                if resume_queue:
                    log_utils.log_event(
                        self._logger,
                        logging.INFO,
                        "batch_update_resumed_after_hub_upgrade",
                        batch_id=batch_id,
                        hub_version=HUB_VERSION,
                        persist=True,
                    )
                    self._start_plugin_queue_thread(batch_id)
                return

            try:
                hub_status = self.hub_updater.status()
            except SecurityBoundaryError:
                hub_status = {"status": "failed", "message": "无法查询 Hub 更新服务状态"}
            if hub_status.get("status") == "installing":
                self._start_hub_watch(batch_id)
                return
            self._fail_hub_batch(
                batch_id,
                str(hub_status.get("message") or "Hub 更新未完成，已中止后续插件更新"),
            )
            return

        # Previously running pure-plugin batch was interrupted by a Hub restart.
        now = int(self.wall_clock())
        with self._lock:
            cur = self._batch
            if not cur or cur.get("batchId") != batch_id:
                return
            for it in cur["items"]:
                if it.get("status") == "running":
                    it["status"] = "interrupted"
                    it["stage"] = "服务重启中断"
                    it["detail"] = "服务重启导致更新中断，请刷新确认当前状态"
                    it["errorCode"] = "INTERRUPTED_BY_RESTART"
                    it["error"] = "服务重启导致更新中断，请刷新确认当前状态"
                    it["percent"] = None
                    it["progressMode"] = "indeterminate"
                elif it.get("status") == "queued":
                    it["status"] = "cancelled"
                    it["stage"] = "已取消"
                    it["detail"] = "批次因服务重启中止"
            cur["status"] = "failed"
            cur["currentTarget"] = None
            cur["updatedAt"] = now
            cur["finishedAt"] = now
            self._persist_batch_locked()
            snap = copy.deepcopy(cur)
        self._push_batch_notification(snap)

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
