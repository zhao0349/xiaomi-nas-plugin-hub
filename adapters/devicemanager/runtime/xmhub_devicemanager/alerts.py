"""Hardware threshold alert evaluation and webhook delivery."""

from __future__ import annotations

import copy
import json
import logging
import math
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import Request as _UrlRequest, urlopen as _url_open

from .common import (
    _as_dict,
    _atomic_write_json,
    _dm_log,
    _read_regular_file_bytes,
    copy_snapshot,
)

ALERT_RECENT_EVENTS_MAX = 50
ALERT_COOLDOWN_MIN_SEC = 60
ALERT_COOLDOWN_MAX_SEC = 86400
ALERT_DEFAULT_COOLDOWN_SEC = 900
WEBHOOK_MAX_TIMEOUT_SEC = 5.0
WEBHOOK_MAX_CONCURRENT = 4
WEBHOOK_URL_MAX_LEN = 512


def _validate_webhook_url(raw_url: Any, *, required: bool) -> str:
    if not isinstance(raw_url, str):
        raise ValueError("Field 'webhook.url' must be a string")
    cleaned = raw_url.strip()
    if not cleaned:
        if required:
            raise ValueError("启用 Webhook 时必须提供有效的 HTTP 或 HTTPS 地址")
        return ""
    if len(cleaned) > WEBHOOK_URL_MAX_LEN:
        raise ValueError(f"Webhook URL length must be <= {WEBHOOK_URL_MAX_LEN}")
    if any(ord(c) <= 32 or ord(c) == 127 for c in cleaned):
        raise ValueError("Webhook URL contains invalid control or whitespace characters")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Webhook URL scheme must be http or https")
    if not parsed.hostname:
        raise ValueError("Webhook URL must include a valid hostname")
    if parsed.port is not None and not (1 <= parsed.port <= 65535):
        raise ValueError("Webhook URL port out of range")
    return cleaned


def _default_webhook_sender(url: str, payload: dict[str, Any], timeout_sec: float = WEBHOOK_MAX_TIMEOUT_SEC) -> bool:
    bounded_timeout = max(0.5, min(WEBHOOK_MAX_TIMEOUT_SEC, float(timeout_sec)))
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req = _UrlRequest(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "xiaomi-device-manager",
        },
    )
    try:
        with _url_open(req, timeout=bounded_timeout) as resp:
            return 200 <= int(getattr(resp, "status", 0) or 0) < 400
    except Exception:
        return False


def _default_alert_rules() -> dict[str, Any]:
    return {
        "cooldownSec": ALERT_DEFAULT_COOLDOWN_SEC,
        "webhook": {
            "enabled": False,
            "url": "",
        },
        "rules": {
            "driveTemp": {"enabled": True, "warn": 50, "critical": 60},
            "sensorTemp": {"enabled": True, "warn": 75, "critical": 85},
            "badSectors": {"enabled": True, "warn": 1, "critical": 10},
            "smartHealth": {"enabled": True},
            "storageUsage": {"enabled": True, "warn": 80, "critical": 90},
        },
    }


def _validate_threshold_rule(
    raw: Any,
    name: str,
    *,
    min_val: float,
    max_val: float,
    integer_only: bool = False,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"Rule '{name}' must be an object")
    unexpected = set(raw.keys()) - {"enabled", "warn", "critical"}
    if unexpected:
        raise ValueError(f"Unexpected fields in rule '{name}': {', '.join(sorted(unexpected))}")
    enabled = raw.get("enabled")
    if not isinstance(enabled, bool):
        raise ValueError(f"Field 'rules.{name}.enabled' must be a boolean")
    warn = raw.get("warn")
    crit = raw.get("critical")
    if integer_only:
        if type(warn) is not int or type(crit) is not int:
            raise ValueError(f"Rule '{name}' thresholds must be integers")
    else:
        if (
            not isinstance(warn, (int, float))
            or isinstance(warn, bool)
            or not math.isfinite(float(warn))
            or not isinstance(crit, (int, float))
            or isinstance(crit, bool)
            or not math.isfinite(float(crit))
        ):
            raise ValueError(f"Rule '{name}' thresholds must be finite numbers")
    if float(warn) < min_val or float(crit) > max_val or float(warn) >= float(crit):
        raise ValueError(
            f"Rule '{name}' thresholds must satisfy {min_val} <= warn < critical <= {max_val}"
        )
    return {
        "enabled": enabled,
        "warn": int(warn) if integer_only else round(float(warn), 1),
        "critical": int(crit) if integer_only else round(float(crit), 1),
    }


def _validate_alert_rules_payload(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ValueError("Alert rules payload must be a JSON object")
    unexpected = set(body.keys()) - {"cooldownSec", "webhook", "rules"}
    if unexpected:
        raise ValueError(f"Unexpected fields: {', '.join(sorted(unexpected))}")

    cooldown_sec = body.get("cooldownSec")
    if type(cooldown_sec) is not int or not (ALERT_COOLDOWN_MIN_SEC <= cooldown_sec <= ALERT_COOLDOWN_MAX_SEC):
        raise ValueError(
            f"Field 'cooldownSec' must be an integer between {ALERT_COOLDOWN_MIN_SEC} and {ALERT_COOLDOWN_MAX_SEC}"
        )

    raw_webhook = body.get("webhook")
    if not isinstance(raw_webhook, dict):
        raise ValueError("Field 'webhook' must be an object")
    wh_unexpected = set(raw_webhook.keys()) - {"enabled", "url"}
    if wh_unexpected:
        raise ValueError(f"Unexpected fields in 'webhook': {', '.join(sorted(wh_unexpected))}")
    wh_enabled = raw_webhook.get("enabled")
    if not isinstance(wh_enabled, bool):
        raise ValueError("Field 'webhook.enabled' must be a boolean")
    wh_url = _validate_webhook_url(raw_webhook.get("url", ""), required=wh_enabled)

    raw_rules = body.get("rules")
    if not isinstance(raw_rules, dict):
        raise ValueError("Field 'rules' must be an object")
    expected_rule_keys = {"driveTemp", "sensorTemp", "badSectors", "smartHealth", "storageUsage"}
    rules_unexpected = set(raw_rules.keys()) - expected_rule_keys
    if rules_unexpected:
        raise ValueError(f"Unexpected rules: {', '.join(sorted(rules_unexpected))}")

    raw_smart_health = raw_rules.get("smartHealth")
    if not isinstance(raw_smart_health, dict) or not isinstance(raw_smart_health.get("enabled"), bool):
        raise ValueError("Rule 'smartHealth' must be an object with boolean 'enabled'")
    if set(raw_smart_health.keys()) - {"enabled"}:
        raise ValueError("Unexpected fields in rule 'smartHealth'")

    return {
        "cooldownSec": cooldown_sec,
        "webhook": {"enabled": wh_enabled, "url": wh_url},
        "rules": {
            "driveTemp": _validate_threshold_rule(raw_rules.get("driveTemp"), "driveTemp", min_val=20, max_val=100),
            "sensorTemp": _validate_threshold_rule(raw_rules.get("sensorTemp"), "sensorTemp", min_val=30, max_val=120),
            "badSectors": _validate_threshold_rule(
                raw_rules.get("badSectors"), "badSectors", min_val=1, max_val=100000, integer_only=True
            ),
            "smartHealth": {"enabled": raw_smart_health["enabled"]},
            "storageUsage": _validate_threshold_rule(raw_rules.get("storageUsage"), "storageUsage", min_val=10, max_val=100),
        },
    }


class HardwareAlertManager:
    """Evaluates hardware threshold rules with hysteresis, cooldowns, Hub notifications, and webhooks."""

    _HYSTERESIS = {
        "driveTemp": 2.0,
        "sensorTemp": 3.0,
        "badSectors": 0.0,
        "storageUsage": 2.0,
    }
    _SEVERITY_RANK = {"ok": 0, "warning": 1, "critical": 2}

    def __init__(
        self,
        state_dir: Path,
        *,
        wall_clock: Callable[[], float] = time.time,
        notifier: Any = None,
        webhook_sender: Callable[[str, dict[str, Any], float], bool] | None = None,
        webhook_timeout_sec: float = WEBHOOK_MAX_TIMEOUT_SEC,
        logger: logging.Logger | None = None,
    ) -> None:
        self.state_dir = state_dir
        self.wall_clock = wall_clock
        self.notifier = notifier
        self.webhook_sender = webhook_sender or _default_webhook_sender
        self.webhook_timeout_sec = max(0.5, min(WEBHOOK_MAX_TIMEOUT_SEC, float(webhook_timeout_sec)))
        self.logger = logger
        self.rules_file = state_dir / "alert-rules.json"
        self.state_file = state_dir / "alert-state.json"

        self._lock = threading.Lock()
        self._webhook_sem = threading.Semaphore(WEBHOOK_MAX_CONCURRENT)
        self._rules: dict[str, Any] = self._load_rules()
        self._state: dict[str, Any] = self._load_state()
        self._active_alerts: dict[str, dict[str, Any]] = {}

    def _load_rules(self) -> dict[str, Any]:
        try:
            raw_bytes = _read_regular_file_bytes(self.rules_file, max_bytes=32768)
            parsed = json.loads(raw_bytes.decode("utf-8"))
            return _validate_alert_rules_payload(parsed)
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            return _default_alert_rules()

    def _load_state(self) -> dict[str, Any]:
        try:
            raw_bytes = _read_regular_file_bytes(self.state_file, max_bytes=256 * 1024)
            parsed = json.loads(raw_bytes.decode("utf-8"))
            if isinstance(parsed, dict):
                entries = parsed.get("entries")
                events = parsed.get("recentEvents")
                return {
                    "entries": entries if isinstance(entries, dict) else {},
                    "recentEvents": [e for e in events if isinstance(e, dict)][:ALERT_RECENT_EVENTS_MAX]
                    if isinstance(events, list)
                    else [],
                }
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            pass
        return {"entries": {}, "recentEvents": []}

    def _save_state_locked(self) -> None:
        try:
            _atomic_write_json(self.state_file, self._state, mode=0o600)
        except OSError:
            pass

    def update_rules(self, body: Any) -> dict[str, Any]:
        validated = _validate_alert_rules_payload(body)
        with self._lock:
            self._rules = validated
            _atomic_write_json(self.rules_file, self._rules, mode=0o600)
            return self._status_locked()

    def _classify_with_hysteresis(
        self,
        rule_key: str,
        value: float,
        warn: float,
        critical: float,
        prev_severity: str,
    ) -> str:
        hyst = self._HYSTERESIS.get(rule_key, 0.0)
        if value >= critical:
            return "critical"
        if prev_severity == "critical" and value >= (critical - hyst):
            return "critical"
        if value >= warn:
            return "warning"
        if prev_severity in ("warning", "critical") and value >= (warn - hyst):
            return "warning"
        return "ok"

    def _dispatch_webhook_async(self, url: str, event: dict[str, Any]) -> None:
        if not self._webhook_sem.acquire(blocking=False):
            _dm_log(self.logger, logging.WARNING, "alert_webhook_dropped_busy")
            return

        def _worker() -> None:
            try:
                ok = self.webhook_sender(url, event, self.webhook_timeout_sec)
                if not ok:
                    _dm_log(self.logger, logging.WARNING, "alert_webhook_delivery_failed", rule=event.get("rule"))
            except Exception as exc:
                _dm_log(
                    self.logger,
                    logging.WARNING,
                    "alert_webhook_exception",
                    rule=event.get("rule"),
                    exc_type=type(exc).__name__,
                )
            finally:
                self._webhook_sem.release()

        threading.Thread(target=_worker, name="dm-alert-webhook", daemon=True).start()

    def evaluate(
        self,
        live_snapshot: dict[str, Any] | None,
        drives_snapshot: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        now_wall = float(self.wall_clock())
        now_ms = int(now_wall * 1000)

        with self._lock:
            rules_cfg = copy_snapshot(self._rules)
            entries: dict[str, Any] = self._state.setdefault("entries", {})
            recent_events: list[dict[str, Any]] = self._state.setdefault("recentEvents", [])
            cooldown_sec = int(rules_cfg["cooldownSec"])
            rules = rules_cfg["rules"]

            # Build list of observations: (alert_key, rule_key, target, severity, title, detail, value, threshold)
            observations: list[tuple[str, str, str, str, str, str, Any, Any]] = []
            seen_keys: set[str] = set()

            if isinstance(live_snapshot, dict):
                # 1. System temperature sensors
                st_rule = rules["sensorTemp"]
                if st_rule["enabled"]:
                    for temp in _as_dict(live_snapshot.get("sensors")).get("temperatures") or []:
                        if not isinstance(temp, dict):
                            continue
                        celsius = temp.get("celsius")
                        if not isinstance(celsius, (int, float)) or isinstance(celsius, bool) or not math.isfinite(float(celsius)):
                            continue
                        target = str(temp.get("id") or temp.get("label") or "sensor")
                        label = str(temp.get("label") or target)
                        key = f"sensorTemp:{target}"
                        seen_keys.add(key)
                        prev_sev = str(_as_dict(entries.get(key)).get("severity") or "ok")
                        sev = self._classify_with_hysteresis(
                            "sensorTemp", float(celsius), float(st_rule["warn"]), float(st_rule["critical"]), prev_sev
                        )
                        thresh = st_rule["critical"] if sev == "critical" else st_rule["warn"]
                        observations.append((
                            key,
                            "sensorTemp",
                            label,
                            sev,
                            f"{'严重' if sev == 'critical' else '警告'}：温度传感器 {label} 过高",
                            f"{label} 当前温度 {float(celsius):.1f}°C（阈值 {thresh}°C）",
                            round(float(celsius), 1),
                            thresh,
                        ))

                # 2. /nas/pool0 storage usage
                su_rule = rules["storageUsage"]
                if su_rule["enabled"]:
                    storage = _as_dict(live_snapshot.get("storage"))
                    pct = storage.get("percent")
                    mount = str(storage.get("mount") or "/nas/pool0")
                    if isinstance(pct, (int, float)) and not isinstance(pct, bool) and math.isfinite(float(pct)):
                        key = f"storageUsage:{mount}"
                        seen_keys.add(key)
                        prev_sev = str(_as_dict(entries.get(key)).get("severity") or "ok")
                        sev = self._classify_with_hysteresis(
                            "storageUsage", float(pct), float(su_rule["warn"]), float(su_rule["critical"]), prev_sev
                        )
                        thresh = su_rule["critical"] if sev == "critical" else su_rule["warn"]
                        observations.append((
                            key,
                            "storageUsage",
                            mount,
                            sev,
                            f"{'严重' if sev == 'critical' else '警告'}：存储池 {mount} 空间不足",
                            f"{mount} 已使用 {float(pct):.1f}%（阈值 {thresh}%）",
                            round(float(pct), 1),
                            thresh,
                        ))

            # 3. Drive rules (temperature, bad sectors, SMART health)
            drives_fresh = (
                isinstance(drives_snapshot, dict)
                and bool(drives_snapshot.get("available"))
                and drives_snapshot.get("stale") is not True
            )
            if drives_fresh:
                cached_at_ms = drives_snapshot.get("cachedAtMs")
                raw_ttl_sec = drives_snapshot.get("ttlSec")
                max_age_ms = (
                    float(raw_ttl_sec) * 1000.0
                    if isinstance(raw_ttl_sec, (int, float))
                    and not isinstance(raw_ttl_sec, bool)
                    and math.isfinite(float(raw_ttl_sec))
                    and float(raw_ttl_sec) > 0
                    else 300_000.0
                )
                if (
                    isinstance(cached_at_ms, (int, float))
                    and not isinstance(cached_at_ms, bool)
                    and math.isfinite(float(cached_at_ms))
                    and (now_ms - float(cached_at_ms)) > max_age_ms
                ):
                    drives_fresh = False

            if drives_fresh:
                dt_rule = rules["driveTemp"]
                bs_rule = rules["badSectors"]
                sh_rule = rules["smartHealth"]
                for drv in drives_snapshot.get("items") or []:
                    if (
                        not isinstance(drv, dict)
                        or drv.get("standby")
                        or drv.get("powerState") in ("standby", "unknown")
                        or drv.get("smartAvailable") is False
                    ):
                        continue
                    device = str(drv.get("device") or "")
                    if not device:
                        continue

                    if dt_rule["enabled"]:
                        dtemp = drv.get("temperatureCelsius")
                        if isinstance(dtemp, (int, float)) and not isinstance(dtemp, bool) and math.isfinite(float(dtemp)):
                            key = f"driveTemp:{device}"
                            seen_keys.add(key)
                            prev_sev = str(_as_dict(entries.get(key)).get("severity") or "ok")
                            sev = self._classify_with_hysteresis(
                                "driveTemp", float(dtemp), float(dt_rule["warn"]), float(dt_rule["critical"]), prev_sev
                            )
                            thresh = dt_rule["critical"] if sev == "critical" else dt_rule["warn"]
                            observations.append((
                                key,
                                "driveTemp",
                                device,
                                sev,
                                f"{'严重' if sev == 'critical' else '警告'}：硬盘 {device} 温度过高",
                                f"硬盘 {device} 温度 {float(dtemp):.0f}°C（阈值 {thresh}°C）",
                                round(float(dtemp), 1),
                                thresh,
                            ))

                    if bs_rule["enabled"]:
                        reallocated = drv.get("reallocatedSectors")
                        pending = drv.get("pendingSectors")
                        uncorr = drv.get("offlineUncorrectable")
                        if any(isinstance(v, int) and not isinstance(v, bool) for v in (reallocated, pending, uncorr)):
                            total_bad = sum(
                                int(v) for v in (reallocated, pending, uncorr) if isinstance(v, int) and not isinstance(v, bool) and v > 0
                            )
                            key = f"badSectors:{device}"
                            seen_keys.add(key)
                            prev_sev = str(_as_dict(entries.get(key)).get("severity") or "ok")
                            sev = self._classify_with_hysteresis(
                                "badSectors", float(total_bad), float(bs_rule["warn"]), float(bs_rule["critical"]), prev_sev
                            )
                            thresh = bs_rule["critical"] if sev == "critical" else bs_rule["warn"]
                            observations.append((
                                key,
                                "badSectors",
                                device,
                                sev,
                                f"{'严重' if sev == 'critical' else '警告'}：硬盘 {device} 检测到坏道扇区",
                                f"硬盘 {device} 异常扇区合计 {total_bad}（阈值 {thresh}）",
                                total_bad,
                                thresh,
                            ))

                    if sh_rule["enabled"] and drv.get("smartPassed") is not None:
                        key = f"smartHealth:{device}"
                        seen_keys.add(key)
                        sev = "critical" if drv.get("smartPassed") is False else "ok"
                        observations.append((
                            key,
                            "smartHealth",
                            device,
                            sev,
                            f"严重：硬盘 {device} SMART 健康检测失败",
                            f"硬盘 {device} SMART 整体状态异常，请尽快备份数据并排查硬盘故障",
                            False if sev == "critical" else True,
                            True,
                        ))

            emitted: list[dict[str, Any]] = []
            state_dirty = False
            next_active: dict[str, dict[str, Any]] = {}

            for key, rule_key, target, sev, title, detail, value, threshold in observations:
                prev_entry = _as_dict(entries.get(key))
                prev_sev = str(prev_entry.get("severity") or "ok")
                last_notified = prev_entry.get("lastNotifiedAt")
                last_notified_f = float(last_notified) if isinstance(last_notified, (int, float)) else None

                if sev == "ok":
                    if prev_sev != "ok":
                        entries[key] = {
                            "severity": "ok",
                            "lastNotifiedAt": last_notified_f,
                            "updatedAtMs": now_ms,
                        }
                        state_dirty = True
                    continue

                alert_item = {
                    "key": key,
                    "rule": rule_key,
                    "target": target,
                    "severity": sev,
                    "title": title,
                    "detail": detail,
                    "value": value,
                    "threshold": threshold,
                    "updatedAtMs": now_ms,
                }
                next_active[key] = alert_item

                escalated = self._SEVERITY_RANK[sev] > self._SEVERITY_RANK.get(prev_sev, 0)
                cooldown_elapsed = last_notified_f is None or (now_wall - last_notified_f) >= cooldown_sec
                if escalated or cooldown_elapsed:
                    event = {
                        "id": f"al-{now_ms}-{secrets.token_hex(3)}",
                        "source": "devicemanager",
                        "event": "hardware_alert",
                        "key": key,
                        "rule": rule_key,
                        "target": target,
                        "severity": sev,
                        "title": title,
                        "detail": detail,
                        "value": value,
                        "threshold": threshold,
                        "timestampMs": now_ms,
                    }
                    entries[key] = {
                        "severity": sev,
                        "lastNotifiedAt": now_wall,
                        "updatedAtMs": now_ms,
                    }
                    recent_events.insert(0, event)
                    del recent_events[ALERT_RECENT_EVENTS_MAX:]
                    emitted.append(event)
                    state_dirty = True
                elif prev_sev != sev:
                    entries[key] = {
                        "severity": sev,
                        "lastNotifiedAt": last_notified_f,
                        "updatedAtMs": now_ms,
                    }
                    state_dirty = True

            # Preserve active alerts only for live-snapshot rules when live_snapshot was omitted.
            # Stale/unavailable drive snapshots or standby/unknown drives are never kept as current facts.
            for old_key, old_alert in self._active_alerts.items():
                if old_key not in seen_keys:
                    rk = old_alert.get("rule")
                    if rk in rules and rules[rk].get("enabled"):
                        if rk in ("sensorTemp", "storageUsage") and live_snapshot is None:
                            next_active[old_key] = old_alert

            self._active_alerts = next_active
            if state_dirty:
                self._save_state_locked()

            webhook_cfg = rules_cfg["webhook"]

        # Perform Hub Notification Center & Webhook dispatches outside self._lock
        for event in emitted:
            if self.notifier is not None:
                self.notifier.upsert(
                    f"alert:{event['key']}",
                    title=event["title"],
                    status="failed" if event["severity"] == "critical" else "interrupted",
                    stage=event["severity"],
                    detail=event["detail"],
                    error=event["detail"] if event["severity"] == "critical" else None,
                )
            if webhook_cfg["enabled"] and webhook_cfg["url"]:
                self._dispatch_webhook_async(webhook_cfg["url"], event)

        return emitted

    def _status_locked(self) -> dict[str, Any]:
        active_list = sorted(
            self._active_alerts.values(),
            key=lambda item: (0 if item.get("severity") == "critical" else 1, str(item.get("key") or "")),
        )
        return {
            "rules": copy.deepcopy(self._rules),
            "activeAlerts": copy.deepcopy(active_list),
            "recentEvents": copy.deepcopy(self._state.get("recentEvents") or []),
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()

    def summary(self) -> dict[str, Any]:
        with self._lock:
            active_list = sorted(
                self._active_alerts.values(),
                key=lambda item: (0 if item.get("severity") == "critical" else 1, str(item.get("key") or "")),
            )
            crit = sum(1 for a in active_list if a.get("severity") == "critical")
            warn = sum(1 for a in active_list if a.get("severity") == "warning")
            return {
                "activeCount": len(active_list),
                "criticalCount": crit,
                "warningCount": warn,
                "activeAlerts": copy_snapshot(active_list),
            }
