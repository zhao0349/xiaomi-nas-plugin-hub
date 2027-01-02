"""UPS supply monitoring, auto-shutdown countdown, and companion pairing."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .common import (
    COMMAND_TIMEOUT_RC,
    _atomic_write_json,
    _default_boottime,
    _default_cmd_runner,
    _dm_log,
    _read_regular_file_bytes,
    _read_text,
)

UPS_SHUTDOWN_AFTER_SEC = 300
UPS_RETRY_THROTTLE_SEC = 30
UPS_MAX_SAMPLE_GAP_SEC = 30
UPS_SAMPLE_CHECKPOINT_SEC = 10
UPS_UCI_STAT_PATHS = (Path("/etc/config/system"), Path("/tmp/.uci/system"))
UPS_UCI_CACHE_TTL_SEC = 15.0
UPS_POLL_ACTIVE_SEC = 1.0
UPS_POLL_ADAPTER_IDLE_SEC = 5.0
UPS_POLL_DISCONNECTED_IDLE_SEC = 10.0
UPS_SUPPLY_MODES = ("ADAPTER", "UPS", "DISABLE")
UPS_TICKET_TTL_SECONDS = 15 * 60


def _unquote_uci_value(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1].replace("'\\''", "'").strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return value[1:-1].strip()
    return value


def _parse_uci_show_system(output: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or "=" not in line:
            continue
        key, _, raw_val = line.partition("=")
        key = key.strip()
        if not key.startswith("system."):
            continue
        parsed[key] = _unquote_uci_value(raw_val)
    return parsed


class UpsMonitor:
    """Independent UPS state & countdown monitor with default-off auto-shutdown policy."""

    def __init__(
        self,
        state_dir: Path,
        cmd_runner: Callable[[list[str], float], tuple[int, str, str]] = _default_cmd_runner,
        clock: Callable[[], float] = _default_boottime,
        wall_clock: Callable[[], float] = time.time,
        boot_id_reader: Callable[[], str | None] | None = None,
        shutdown_executor: Callable[[], None] | None = None,
        shutdown_after_sec: int = UPS_SHUTDOWN_AFTER_SEC,
        retry_throttle_sec: int = UPS_RETRY_THROTTLE_SEC,
        logger: logging.Logger | None = None,
        uci_stat_paths: tuple[Path, ...] | list[Path] | None = None,
    ) -> None:
        self.state_dir = state_dir
        self._logger = logger
        self.config_file = state_dir / "config.json"
        self.timer_file = state_dir / "ups-timer.json"
        self.cmd_runner = cmd_runner
        self.clock = clock
        self.wall_clock = wall_clock
        self.boot_id_reader = boot_id_reader or (
            lambda: _read_text(Path("/proc/sys/kernel/random/boot_id"))
        )
        self.shutdown_executor = shutdown_executor or self._default_poweroff
        self.shutdown_after_sec = shutdown_after_sec
        self.retry_throttle_sec = retry_throttle_sec
        if uci_stat_paths is not None:
            self._uci_stat_paths: tuple[Path, ...] | None = tuple(Path(p) for p in uci_stat_paths)
        elif cmd_runner is _default_cmd_runner:
            self._uci_stat_paths = UPS_UCI_STAT_PATHS
        else:
            self._uci_stat_paths = None

        self._lock = threading.Lock()
        self._sample_ready = threading.Condition(self._lock)
        self._tick_lock = threading.Lock()
        self.wakeup_event = threading.Event()
        self._watch_waiters = 0
        self._uci_cache_sig: tuple[tuple[int, int, int, int, int] | None, ...] | None = None
        self._uci_cache_value: tuple[str | None, str | None, str | None] | None = None
        self._uci_cache_boottime: float | None = None
        self._boot_id = self.boot_id_reader()
        self._policy_enabled = self._load_policy()
        self._started_boottime: float | None = None
        self._started_at: int | None = None
        self._last_shutdown_attempt: float | None = None
        self._shutdown_request: str | None = None
        self._request_revision = 0
        self._last_state: str | None = None
        self._last_health: str | None = None
        self._device_power: str | None = None
        self._sampled_at_ms: int | None = None
        self._sample_boottime = 0.0
        self._last_ups_boottime: float | None = None
        self._timer_checkpoint_bt: float | None = None
        self._client_seqs: dict[str, int] = {}
        self._load_timer()

    def _default_poweroff(self) -> None:
        rc, _out, err = self.cmd_runner(["systemctl", "poweroff"], 10.0)
        if rc == COMMAND_TIMEOUT_RC or rc < 0:
            # The caller timed out or was killed. The manager may already have queued the request.
            raise subprocess.SubprocessError(f"systemctl poweroff result unavailable ({rc})")
        if rc != 0:
            raise RuntimeError(f"systemctl poweroff failed ({rc}): {err.strip()}")

    def _load_policy(self) -> bool:
        try:
            raw = _read_regular_file_bytes(self.config_file, max_bytes=65536).decode("utf-8")
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get("upsAutoShutdown"), bool):
                return data["upsAutoShutdown"]
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
        return False

    def _save_policy(self, enabled: bool) -> None:
        payload: dict[str, Any] = {}
        try:
            raw = _read_regular_file_bytes(self.config_file, max_bytes=65536).decode("utf-8")
            existing = json.loads(raw)
            if isinstance(existing, dict):
                payload.update(existing)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
        payload["upsAutoShutdown"] = bool(enabled)
        _atomic_write_json(self.config_file, payload)

    def _load_timer(self) -> None:
        if not self._policy_enabled:
            self._unlink_timer_file()
            return
        try:
            raw = _read_regular_file_bytes(self.timer_file, max_bytes=16384).decode("utf-8")
            saved = json.loads(raw)
            if not isinstance(saved, dict):
                self._unlink_timer_file()
                return
            saved_boot = saved.get("boot_id")
            raw_bt = saved["started_boottime"]
            raw_at = saved["started_at"]
            if isinstance(raw_bt, bool) or isinstance(raw_at, bool):
                self._unlink_timer_file()
                return
            started_bt = float(raw_bt)
            started_at = int(raw_at)
            now_bt = self.clock()
            if (
                not self._boot_id
                or saved_boot != self._boot_id
                or not math.isfinite(started_bt)
                or started_bt < 0
                or started_bt > now_bt
            ):
                self._unlink_timer_file()
                return
            self._started_boottime = started_bt
            self._started_at = started_at
            request = saved.get("shutdown_request")
            attempt = saved.get("last_shutdown_attempt")
            if (
                request in ("pending", "failed", "unconfirmed", "accepted")
                and type(attempt) in (int, float)
                and started_bt <= attempt <= now_bt
            ):
                self._last_shutdown_attempt = attempt
                # The old process cannot report the result of an in-flight command after restart.
                self._shutdown_request = "unconfirmed" if request == "pending" else request
            last_sample = saved.get("last_ups_boottime")
            if (type(last_sample) in (int, float) and math.isfinite(last_sample)
                    and started_bt <= last_sample <= now_bt
                    and now_bt - last_sample <= UPS_MAX_SAMPLE_GAP_SEC):
                self._last_ups_boottime = float(last_sample)
                self._timer_checkpoint_bt = float(last_sample)
            elif self._shutdown_request != "accepted":
                # Legacy state or a long observation gap does not prove
                # continuous battery power.
                self._started_boottime = None
                self._started_at = None
                self._last_shutdown_attempt = None
                self._shutdown_request = None
                self._unlink_timer_file()
        except (OSError, UnicodeDecodeError, ValueError, TypeError, KeyError, OverflowError, json.JSONDecodeError):
            self._unlink_timer_file()

    def _save_timer(self) -> None:
        try:
            _atomic_write_json(
                self.timer_file,
                {
                    "boot_id": self._boot_id,
                    "started_boottime": self._started_boottime,
                    "started_at": self._started_at,
                    "shutdown_request": self._shutdown_request,
                    "last_shutdown_attempt": self._last_shutdown_attempt,
                    "last_ups_boottime": self._last_ups_boottime,
                },
            )
            self._timer_checkpoint_bt = self._last_ups_boottime
        except OSError:
            pass

    def _unlink_timer_file(self) -> None:
        try:
            self.timer_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _reset_timer_locked(self) -> None:
        if self._started_boottime is not None:
            self._request_revision += 1
            self._sample_ready.notify_all()
        self._started_boottime = None
        self._started_at = None
        self._last_shutdown_attempt = None
        self._shutdown_request = None
        self._last_ups_boottime = None
        self._timer_checkpoint_bt = None
        self._unlink_timer_file()

    def _read_uci_stat_signature(self) -> tuple[tuple[int, int, int, int, int] | None, ...] | None:
        if not self._uci_stat_paths:
            return None
        entries: list[tuple[int, int, int, int, int] | None] = []
        any_present = False
        for path in self._uci_stat_paths:
            try:
                st = os.stat(path)
            except FileNotFoundError:
                entries.append(None)
            except OSError:
                return None
            else:
                any_present = True
                entries.append((st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size))
        if not any_present:
            return None
        return tuple(entries)

    def read_uci_ups(self, *, force: bool = False) -> tuple[str | None, str | None, str | None]:
        stat_enabled = bool(self._uci_stat_paths)
        sig = self._read_uci_stat_signature() if stat_enabled else None
        if stat_enabled and not force and sig is not None:
            now_bt = self.clock()
            with self._lock:
                if (
                    not self._policy_enabled
                    and self._watch_waiters == 0
                    and self._uci_cache_value is not None
                    and self._uci_cache_sig == sig
                    and self._last_state == "ADAPTER"
                    and self._uci_cache_value[0] == "ADAPTER"
                    and self._uci_cache_boottime is not None
                    and 0.0 <= now_bt - self._uci_cache_boottime < UPS_UCI_CACHE_TTL_SEC
                ):
                    return self._uci_cache_value

        rc, out, _ = self.cmd_runner(["uci", "-q", "show", "system"], 2.0)
        parsed = _parse_uci_show_system(out) if rc == 0 else {}
        if parsed:
            state = parsed.get("system.ups.state", "").upper()
            health = parsed.get("system.ups.health", "").upper()
            device_power = parsed.get("system.device.power", "").lower()
        else:
            def read(key: str) -> str:
                key_rc, key_out, _ = self.cmd_runner(["uci", "-q", "get", key], 2.0)
                return key_out.strip() if key_rc == 0 else ""

            state = read("system.ups.state").upper()
            health = read("system.ups.health").upper()
            device_power = read("system.device.power").lower()

        result = (
            state or None,
            health or None,
            device_power if device_power in ("wake", "sleep") else None,
        )
        if stat_enabled:
            with self._lock:
                if sig is not None:
                    self._uci_cache_sig = sig
                    self._uci_cache_value = result
                    self._uci_cache_boottime = self.clock()
                else:
                    self._uci_cache_sig = None
                    self._uci_cache_value = None
                    self._uci_cache_boottime = None
        return result

    def _record_sample_locked(
        self, state: str | None, health: str | None, device_power: str | None, sampled_bt: float
    ) -> None:
        prev_state = self._last_state
        self._last_state = state
        self._last_health = health
        self._device_power = device_power
        self._sample_boottime = sampled_bt
        self._sampled_at_ms = int(self.wall_clock() * 1000)
        if state is not None and prev_state != state:
            lvl = logging.WARNING if state == "UPS" or prev_state == "UPS" else logging.INFO
            _dm_log(
                self._logger,
                lvl,
                "ups_state_changed",
                prev=prev_state or "unknown",
                state=state,
                health=health or "unknown",
                persist=(state == "UPS" or prev_state == "UPS"),
            )
        if self._started_boottime is not None and (not self._policy_enabled or state != "UPS"):
            # An unreadable supply cannot undo an already accepted request.
            preserve_accepted = (
                self._policy_enabled and self._shutdown_request == "accepted"
                and state not in UPS_SUPPLY_MODES
            )
            if not preserve_accepted:
                if self._policy_enabled and state not in UPS_SUPPLY_MODES:
                    _dm_log(self._logger, logging.WARNING, "ups_countdown_cancelled",
                            reason="unknown_supply", persist=True)
                self._reset_timer_locked()
        self._sample_ready.notify_all()

    def set_policy(
        self,
        enabled: bool,
        *,
        client_id: str | None = None,
        client_seq: int | None = None,
    ) -> dict[str, Any]:
        """Persist and update UPS auto-shutdown policy.

        Ordering scope: (client_id, client_seq) enforces monotonic ordering
        within the same mounted UI instance so a timed-out in-flight request
        cannot overwrite a newer toggle from that instance. It does not aim to
        provide cross-instance/multi-tab global linearizability (which would
        require a server-side revision/CAS token if mandated in the future).
        """
        target_enabled = bool(enabled)
        with self._lock:
            stale = False
            if client_seq is not None and client_seq > 0:
                key = (client_id or "default").strip() or "default"
                last_seq = self._client_seqs.get(key, 0)
                if client_seq <= last_seq:
                    stale = True
            if not stale:
                self._save_policy(target_enabled)
                if client_seq is not None and client_seq > 0:
                    key = (client_id or "default").strip() or "default"
                    self._client_seqs.pop(key, None)
                    self._client_seqs[key] = client_seq
                    if len(self._client_seqs) > 64:
                        oldest_key = next(iter(self._client_seqs))
                        if oldest_key != key:
                            self._client_seqs.pop(oldest_key, None)
                self._policy_enabled = target_enabled
                if not self._policy_enabled:
                    self._reset_timer_locked()
                else:
                    self.wakeup_event.set()
            snap = self._format_snapshot_locked(self.clock())
        if not stale:
            _dm_log(
                self._logger,
                logging.INFO,
                "ups_policy_changed",
                enabled=target_enabled,
                persist=True,
            )
        snap["applied"] = not stale
        return snap

    def _attempt_due_locked(self, now_bt: float) -> bool:
        return (
            self._started_boottime is not None
            and now_bt - self._started_boottime >= self.shutdown_after_sec
            and self._shutdown_request != "accepted"
            and (self._last_shutdown_attempt is None or now_bt - self._last_shutdown_attempt >= self.retry_throttle_sec)
        )

    def _set_shutdown_request_locked(self, state: str) -> None:
        self._shutdown_request = state
        self._request_revision += 1
        self._save_timer()
        self._sample_ready.notify_all()

    def tick(self) -> dict[str, Any]:
        with self._tick_lock:
            state, health, device_power = self.read_uci_ups()
            now_bt = self.clock()

            with self._lock:
                self._record_sample_locked(state, health, device_power, now_bt)
                if not self._policy_enabled or state != "UPS":
                    return self._format_snapshot_locked(now_bt)

                if (self._started_boottime is not None and self._shutdown_request != "accepted"
                        and (self._last_ups_boottime is None
                             or not 0 <= now_bt - self._last_ups_boottime <= UPS_MAX_SAMPLE_GAP_SEC)):
                    self._reset_timer_locked()
                self._last_ups_boottime = now_bt
                if self._started_boottime is None:
                    self._started_boottime = now_bt
                    self._started_at = int(self.wall_clock())
                    self._save_timer()
                    _dm_log(
                        self._logger,
                        logging.WARNING,
                        "ups_outage_countdown_started",
                        shutdown_after_sec=self.shutdown_after_sec,
                        persist=True,
                    )

                if (self._shutdown_request != "accepted" and
                        (self._timer_checkpoint_bt is None or now_bt - self._timer_checkpoint_bt >= UPS_SAMPLE_CHECKPOINT_SEC)):
                    self._save_timer()
                if not self._attempt_due_locked(now_bt):
                    return self._format_snapshot_locked(now_bt)

            confirm_state, confirm_health, confirm_power = self.read_uci_ups(force=True)
            confirm_bt = self.clock()
            with self._lock:
                self._record_sample_locked(confirm_state, confirm_health, confirm_power, confirm_bt)
                if not self._policy_enabled or confirm_state != "UPS":
                    return self._format_snapshot_locked(confirm_bt)
                if not 0 <= confirm_bt - now_bt <= UPS_MAX_SAMPLE_GAP_SEC:
                    self._reset_timer_locked()
                    return self._format_snapshot_locked(confirm_bt)
                self._last_ups_boottime = confirm_bt
                if not self._attempt_due_locked(confirm_bt):
                    return self._format_snapshot_locked(confirm_bt)
                self._last_shutdown_attempt = confirm_bt
                self._set_shutdown_request_locked("pending")
                attempt_revision = self._request_revision

            try:
                self.shutdown_executor()
                result = "accepted"
            except (subprocess.TimeoutExpired, TimeoutError):
                result = "unconfirmed"
            except (RuntimeError, OSError, subprocess.CalledProcessError):
                result = "failed"
            except Exception:
                result = "unconfirmed"
            with self._lock:
                # A policy change while systemctl was running may have retired this event.
                if self._request_revision == attempt_revision:
                    self._set_shutdown_request_locked(result)
                _dm_log(
                    self._logger,
                    logging.ERROR if result in ("failed", "unconfirmed") else logging.WARNING,
                    "ups_auto_shutdown_result",
                    result=result,
                    persist=True,
                )
                return self._format_snapshot_locked(self.clock())

    def _format_snapshot_locked(self, now_bt: float) -> dict[str, Any]:
        available = bool(self._last_state or self._last_health)
        # The firmware may initialize HEALTH even with no UPS connected.
        connected = {"ADAPTER": True, "UPS": True, "DISABLE": False}.get(self._last_state or "")
        if self._started_boottime is None or not self._policy_enabled or self._last_state != "UPS":
            timer = {
                "active": False,
                "elapsedSec": 0,
                "remainingSec": None,
                "startedAt": None,
                "bootId": self._boot_id,
            }
        else:
            elapsed = max(0, int(self._sample_boottime - self._started_boottime))
            timer = {
                "active": self._shutdown_request is None,
                "elapsedSec": elapsed,
                "remainingSec": max(0, self.shutdown_after_sec - elapsed) if self._shutdown_request is None else None,
                "startedAt": self._started_at,
                "bootId": self._boot_id,
            }
        timer["shutdownRequest"] = self._shutdown_request
        timer["retryInSec"] = None
        if self._shutdown_request in ("failed", "unconfirmed") and self._last_shutdown_attempt is not None:
            since_attempt = self._sample_boottime - self._last_shutdown_attempt
            timer["retryInSec"] = max(0, math.ceil(self.retry_throttle_sec - since_attempt))
        return {
            "requestRevision": self._request_revision,
            "sampledAtMs": self._sampled_at_ms,
            "sampleBootMs": int(self._sample_boottime * 1000) if self._sampled_at_ms is not None else None,
            "sampleAgeMs": max(0, int((now_bt - self._sample_boottime) * 1000)) if self._sampled_at_ms is not None else None,
            "available": available,
            "state": self._last_state,
            "health": self._last_health,
            "connected": connected,
            "devicePower": self._device_power,
            "policyEnabled": self._policy_enabled,
            "shutdownAfterSec": self.shutdown_after_sec,
            "timer": timer,
        }

    def _ensure_first_sample(self) -> None:
        with self._lock:
            if self._sampled_at_ms is not None:
                return
        state, health, device_power = self.read_uci_ups()
        with self._lock:
            if self._sampled_at_ms is None:
                self._record_sample_locked(state, health, device_power, self.clock())

    def _has_active_shutdown_countdown_locked(self) -> bool:
        if self._started_boottime is None or not self._policy_enabled:
            return False
        return self._last_state == "UPS" or self._shutdown_request in ("pending", "accepted")

    def has_active_shutdown_countdown(self) -> bool:
        with self._lock:
            return self._has_active_shutdown_countdown_locked()

    def poll_interval_sec(self) -> float:
        with self._lock:
            if (
                self._policy_enabled
                or self._last_state == "UPS"
                or self._has_active_shutdown_countdown_locked()
                or self._watch_waiters > 0
            ):
                return UPS_POLL_ACTIVE_SEC
            if self._last_state == "ADAPTER":
                if self._uci_cache_sig is not None:
                    return UPS_POLL_ACTIVE_SEC
                return UPS_POLL_ADAPTER_IDLE_SEC
            return UPS_POLL_DISCONNECTED_IDLE_SEC

    def snapshot(self) -> dict[str, Any]:
        self._ensure_first_sample()
        with self._lock:
            return self._format_snapshot_locked(self.clock())

    def watch(self, previous_mode: str | None, timeout_sec: float = 15.0) -> dict[str, Any]:
        """Return on supply change, a battery sample, or a shutdown request result."""
        self._ensure_first_sample()
        with self._sample_ready:
            initial_bt = self._sample_boottime
            initial_revision = self._request_revision

            def ready() -> bool:
                mode = self._last_state if self._last_state in UPS_SUPPLY_MODES else "UNKNOWN"
                return (
                    mode != previous_mode or self._request_revision != initial_revision
                    or (mode == "UPS" and self._sample_boottime != initial_bt)
                )

            if not ready():
                self._watch_waiters += 1
                self.wakeup_event.set()
                try:
                    self._sample_ready.wait_for(ready, timeout=timeout_sec)
                finally:
                    self._watch_waiters -= 1
            return {
                "ok": True, "sampledAtMs": self._sampled_at_ms,
                "ups": self._format_snapshot_locked(self.clock()),
            }


class UpsMonitorPairing:
    """One LAN-owner-approved Windows installation, with read-only, expiring tickets."""

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / "ups-monitor-pairing.json"

    @staticmethod
    def origin_for_host(host: str) -> str:
        # This exact HTTPS origin will also appear in the plugin's connect-src policy.
        if not re.fullmatch(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::[0-9]{1,5})?", host):
            raise ValueError("无效的局域网 HTTPS 地址")
        parsed = urlparse("https://" + host)
        if not parsed.hostname or parsed.port == 0:
            raise ValueError("无效的局域网 HTTPS 地址或端口")
        hostname = parsed.hostname
        if ":" in hostname:
            hostname = "[" + ipaddress.IPv6Address(hostname).compressed + "]"
        else:
            labels = hostname.rstrip(".").split(".")
            if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                       for label in labels):
                raise ValueError("无效的局域网 HTTPS 主机名")
        return "https://" + hostname + (f":{parsed.port}" if parsed.port not in (None, 443) else "")

    def _read(self) -> dict[str, str] | None:
        try:
            data = json.loads(_read_regular_file_bytes(self.path, max_bytes=2048).decode("utf-8"))
            if (
                isinstance(data, dict)
                and re.fullmatch(r"[a-f0-9]{32}", data["clientId"])
                and re.fullmatch(r"[a-f0-9]{64}", data["secret"])
                and isinstance(data["origin"], str)
                and data["origin"] == "https://" + urlparse(data["origin"]).netloc
            ):
                return {**data, "origin": self.origin_for_host(urlparse(data["origin"]).netloc)}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def status(self) -> dict[str, Any]:
        binding = self._read()
        if not binding:
            return {"ok": True, "paired": False}
        return {"ok": True, "paired": True, "origin": binding["origin"], "clientId": binding["clientId"]}

    def configure(self, body: Any, host: str) -> dict[str, Any]:
        if body == {"action": "revoke"}:
            self.path.unlink(missing_ok=True)
            return {"ok": True, "paired": False}
        if not isinstance(body, dict) or set(body) != {"action", "clientId"} or body["action"] != "authorize":
            raise ValueError("无效的 UPS 配对操作")
        client_id = body["clientId"]
        if not isinstance(client_id, str) or not re.fullmatch(r"[a-f0-9]{32}", client_id):
            raise ValueError("无效的 Windows 配对标识")
        origin = self.origin_for_host(host)
        _atomic_write_json(self.path, {"origin": origin, "clientId": client_id, "secret": secrets.token_hex(32)})
        return {"ok": True, "paired": True, "origin": origin, "clientId": client_id}

    @staticmethod
    def _signature(binding: dict[str, str], expires: int) -> str:
        return hmac.new(bytes.fromhex(binding["secret"]), f"ups-read:{expires}".encode("ascii"), hashlib.sha256).hexdigest()

    def issue_ticket(self, client_id: str) -> dict[str, Any] | None:
        binding = self._read()
        if not binding or client_id != binding["clientId"]:
            return None
        expires = int(time.time()) + UPS_TICKET_TTL_SECONDS
        key = f"{expires}.{self._signature(binding, expires)}"
        return {"ok": True, "origin": binding["origin"], "key": key, "expiresAt": expires, "ttlSec": UPS_TICKET_TTL_SECONDS}

    def accepts_ticket(self, key: str) -> bool:
        match = re.fullmatch(r"([0-9]{1,12})\.([0-9a-f]{64})", key)
        now = time.time()
        if not match or not now < int(match[1]) <= now + UPS_TICKET_TTL_SECONDS:
            return False
        binding = self._read()
        return bool(binding and hmac.compare_digest(match[2], self._signature(binding, int(match[1]))))
