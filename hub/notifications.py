"""Centralized backend notification lifecycle manager, lease GC, and persistence for Hub."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .notification_format import (
    DEFAULT_HUB_OWNER_LABEL as DEFAULT_HUB_OWNER_LABEL,
    build_notification_public_view,
    format_default_owner_label as format_default_owner_label,
    format_hub_operation_display_text as format_hub_operation_display_text,
    notification_sort_key,
)
from .notification_server import (
    InternalNotificationServer as InternalNotificationServer,
    _InternalNotificationHandler as _InternalNotificationHandler,
    _check_internal_peer_cred as _check_internal_peer_cred,
)
from .notification_validation import (
    ACTIVE_ACTION_KINDS as ACTIVE_ACTION_KINDS,
    ACTIVE_NOTIFICATION_STATUSES as ACTIVE_NOTIFICATION_STATUSES,
    DEFAULT_INTERNAL_NOTIFICATION_SOCKET as DEFAULT_INTERNAL_NOTIFICATION_SOCKET,
    DEFAULT_LEASE_MS as DEFAULT_LEASE_MS,
    GC_INTERVAL_SEC as GC_INTERVAL_SEC,
    MAX_LEASE_MS as MAX_LEASE_MS,
    MAX_RETAINED_NOTIFICATIONS as MAX_RETAINED_NOTIFICATIONS,
    MIN_LEASE_MS as MIN_LEASE_MS,
    RECOVERY_ACTION_KINDS as RECOVERY_ACTION_KINDS,
    STATELESS_NOTIFICATION_STATUSES as STATELESS_NOTIFICATION_STATUSES,
    TERMINAL_NOTIFICATION_STATUSES as TERMINAL_NOTIFICATION_STATUSES,
    TERMINAL_RETENTION_MS as TERMINAL_RETENTION_MS,
    VALID_ACTION_KINDS as VALID_ACTION_KINDS,
    VALID_NOTIFICATION_STATUSES as VALID_NOTIFICATION_STATUSES,
    VALID_PROGRESS_MODES as VALID_PROGRESS_MODES,
    NotificationActiveError as NotificationActiveError,
    NotificationValidationError as NotificationValidationError,
    _CONTROL_OR_UNSAFE_RE as _CONTROL_OR_UNSAFE_RE,
    _ID_RE as _ID_RE,
    _INTERNAL_ALLOWED_HEARTBEAT_KEYS as _INTERNAL_ALLOWED_HEARTBEAT_KEYS,
    _INTERNAL_ALLOWED_REMOVE_KEYS as _INTERNAL_ALLOWED_REMOVE_KEYS,
    _INTERNAL_ALLOWED_UPSERT_KEYS as _INTERNAL_ALLOWED_UPSERT_KEYS,
    _INTERNAL_MAX_CONTROL_BYTES as _INTERNAL_MAX_CONTROL_BYTES,
    _INTERNAL_MAX_UPSERT_BYTES as _INTERNAL_MAX_UPSERT_BYTES,
    _OWNER_ID_RE as _OWNER_ID_RE,
    _normalize_lease_ms as _normalize_lease_ms,
    _parse_notification_fields as _parse_notification_fields,
    _require_clean_str as _require_clean_str,
    _validate_link_action as _validate_link_action,
    _validate_safe_same_origin_href as _validate_safe_same_origin_href,
)
from .security import (
    atomic_write_private_bytes,
    ensure_private_dir,
    read_private_json,
)

try:
    from . import log_utils
except ImportError:  # pragma: no cover - optional when notifications.py is isolated
    log_utils = None  # type: ignore[assignment]

OwnerLivenessProbe = Callable[[str, bool], tuple[bool, bool | None]]


class NotificationCenter:
    """Centralized notification manager modeled after Android NotificationManagerService."""

    def __init__(
        self,
        state_file: Path | None = None,
        *,
        owner_liveness_probe: OwnerLivenessProbe | None = None,
        wall_clock: Callable[[], float] = time.time,
        max_retained: int = MAX_RETAINED_NOTIFICATIONS,
        terminal_retention_ms: int = TERMINAL_RETENTION_MS,
        gc_interval_sec: float = GC_INTERVAL_SEC,
        logger: logging.Logger | None = None,
    ) -> None:
        self._state_file = state_file
        self._owner_liveness_probe = owner_liveness_probe
        self._wall_clock = wall_clock
        self._max_retained = max(8, int(max_retained))
        self._terminal_retention_ms = max(1_000, int(terminal_retention_ms))
        self._gc_interval_sec = max(0.05, float(gc_interval_sec))
        self._logger = (
            logger
            if logger is not None
            else (log_utils.get_service_logger("hub") if log_utils is not None and state_file is not None else None)
        )
        self._lock = threading.Lock()
        self._items: dict[str, dict[str, Any]] = {}
        self._gc_stop_event = threading.Event()
        self._gc_thread: threading.Thread | None = None
        if self._state_file is not None:
            self._load_and_reconcile_from_disk()

    def _now_ms(self) -> int:
        return int(self._wall_clock() * 1000)

    def now_ms(self) -> int:
        return self._now_ms()

    def _load_and_reconcile_from_disk(self) -> None:
        if self._state_file is None:
            return
        loaded = read_private_json(self._state_file)
        if not isinstance(loaded, dict):
            return
        raw_items = loaded.get("notifications")
        if not isinstance(raw_items, list):
            return

        now_ms = self._now_ms()
        dirty = False
        for raw in raw_items[-self._max_retained :]:
            if not isinstance(raw, dict):
                dirty = True
                continue
            try:
                rec = self._coerce_stored_record(raw, now_ms=now_ms)
            except NotificationValidationError:
                dirty = True
                continue
            # Active notifications have no surviving in-process owner across Hub restarts; drop stale active records
            # (Hub operations are rebuilt from operation_coordinator immediately on startup).
            if rec["status"] in ACTIVE_NOTIFICATION_STATUSES:
                dirty = True
                continue
            # Drop expired non-interrupted terminal items on load.
            if rec["status"] in ("succeeded", "failed"):
                ref_ts = rec["finishedAtMs"] if rec["finishedAtMs"] is not None else rec["updatedAtMs"]
                if ref_ts > 0 and (now_ms - ref_ts) > self._terminal_retention_ms:
                    dirty = True
                    continue
            self._items[rec["id"]] = rec

        if dirty:
            self._persist_locked()

    def _coerce_stored_record(self, raw: dict[str, Any], *, now_ms: int) -> dict[str, Any]:
        base = _parse_notification_fields(raw, allow_unleased=None, strict_progress=False)
        status = base["status"]
        created_ms = (
            int(raw["createdAtMs"])
            if isinstance(raw.get("createdAtMs"), (int, float)) and not isinstance(raw.get("createdAtMs"), bool)
            else now_ms
        )
        updated_ms = (
            int(raw["updatedAtMs"])
            if isinstance(raw.get("updatedAtMs"), (int, float)) and not isinstance(raw.get("updatedAtMs"), bool)
            else created_ms
        )
        finished_raw = raw.get("finishedAtMs")
        finished_ms = (
            int(finished_raw)
            if isinstance(finished_raw, (int, float)) and not isinstance(finished_raw, bool)
            else (updated_ms if status in TERMINAL_NOTIFICATION_STATUSES else None)
        )
        hb_raw = raw.get("lastHeartbeatAtMs")
        hb_ms = (
            int(hb_raw)
            if isinstance(hb_raw, (int, float)) and not isinstance(hb_raw, bool)
            else updated_ms
        )
        return {
            **base,
            "createdAtMs": created_ms,
            "updatedAtMs": updated_ms,
            "finishedAtMs": finished_ms,
            "lastHeartbeatAtMs": hb_ms,
            "dismissed": bool(raw.get("dismissed", False)),
        }

    def _persist_locked(self) -> None:
        if self._state_file is None:
            return
        ordered = sorted(self._items.values(), key=lambda r: (int(r["createdAtMs"]), str(r["id"])))
        compact = [
            {
                **build_notification_public_view(rec),
                "lastHeartbeatAtMs": int(rec["lastHeartbeatAtMs"]),
                "dismissed": bool(rec["dismissed"]),
            }
            for rec in ordered[-self._max_retained :]
        ]
        payload = {"version": 1, "notifications": compact}
        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            ensure_private_dir(self._state_file.parent, mode=0o700)
            atomic_write_private_bytes(self._state_file, encoded, mode=0o600)
        except OSError:
            pass

    def _prune_locked(self, *, now_ms: int) -> bool:
        changed = False
        for nid in list(self._items.keys()):
            rec = self._items[nid]
            if rec["status"] in ("succeeded", "failed"):
                ref_ts = rec["finishedAtMs"] if rec["finishedAtMs"] is not None else rec["updatedAtMs"]
                if ref_ts > 0 and (now_ms - ref_ts) > self._terminal_retention_ms:
                    self._items.pop(nid, None)
                    changed = True

        if len(self._items) > self._max_retained:
            def _eviction_priority(rec: dict[str, Any]) -> tuple[int, int]:
                # Drop dismissed non-active first, then completed/failed, then interrupted/notice, active last.
                if rec["status"] not in ACTIVE_NOTIFICATION_STATUSES:
                    if rec["dismissed"]:
                        rank = 0
                    elif rec["status"] not in ("interrupted", "notice"):
                        rank = 1
                    else:
                        rank = 2
                else:
                    rank = 3
                return (rank, int(rec["updatedAtMs"]))

            victims = sorted(self._items.values(), key=_eviction_priority)
            excess = len(self._items) - self._max_retained
            for rec in victims[:excess]:
                self._items.pop(rec["id"], None)
                changed = True
        return changed

    def _upsert_internal(
        self,
        payload: dict[str, Any],
        *,
        allow_unleased: bool = False,
        explicit_created_ms: int | None = None,
        explicit_updated_ms: int | None = None,
        explicit_finished_ms: int | None = None,
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise NotificationValidationError("通知负载必须为 JSON 对象")
        base = _parse_notification_fields(
            payload,
            allow_unleased=allow_unleased,
            strict_progress=True,
        )
        nid = base["id"]
        owner_id = base["ownerPluginId"]
        status = base["status"]

        with self._lock:
            now_ms = self._now_ms()
            existing = self._items.get(nid)
            if existing is not None and existing["ownerPluginId"] != owner_id:
                raise NotificationValidationError("通知归属发布者不匹配")
            created_ms = (
                int(existing["createdAtMs"])
                if existing is not None
                else (explicit_created_ms if explicit_created_ms and explicit_created_ms > 0 else now_ms)
            )
            updated_ms = explicit_updated_ms if explicit_updated_ms and explicit_updated_ms > 0 else now_ms
            if status in ACTIVE_NOTIFICATION_STATUSES or status in STATELESS_NOTIFICATION_STATUSES:
                finished_ms: int | None = None
            elif explicit_finished_ms is not None and explicit_finished_ms > 0:
                finished_ms = explicit_finished_ms
            elif existing is not None and existing.get("finishedAtMs") is not None and existing["status"] == status:
                finished_ms = int(existing["finishedAtMs"])
            else:
                finished_ms = updated_ms

            # Anti-resurrection guard: keep dismissed=True against stale terminal/notice updates.
            dismissed = bool(
                existing is not None and existing["dismissed"] and status not in ACTIVE_NOTIFICATION_STATUSES
            )

            prev_status = existing["status"] if existing is not None else None
            content_changed = (
                existing is not None
                and status in STATELESS_NOTIFICATION_STATUSES
                and (
                    existing.get("title") != base["title"]
                    or existing.get("detail") != base["detail"]
                    or existing.get("error") != base["error"]
                )
            )
            rec = {
                **base,
                "createdAtMs": created_ms,
                "updatedAtMs": updated_ms,
                "finishedAtMs": finished_ms,
                "lastHeartbeatAtMs": now_ms,
                "dismissed": dismissed,
            }
            self._items[nid] = rec
            pruned = self._prune_locked(now_ms=now_ms)
            # Flash protection: persist only on creation, status transitions, stateless content updates, or pruning.
            if existing is None or prev_status != status or content_changed or pruned:
                self._persist_locked()
            return build_notification_public_view(rec)

    def upsert(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._upsert_internal(payload, allow_unleased=False)

    def upsert_hub_notification(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Publish or update a Hub-owned unleased notification (e.g. batch update aggregate)."""
        hub_payload = {
            **payload,
            "ownerPluginId": "hub",
            "ownerLabel": str(payload.get("ownerLabel") or DEFAULT_HUB_OWNER_LABEL),
            "leaseMs": None,
        }
        return self._upsert_internal(hub_payload, allow_unleased=True)

    def heartbeat(self, notification_id: str, *, owner_plugin_id: str | None = None) -> bool:
        nid = _require_clean_str(notification_id, "id", required=True, max_len=96)
        if not _ID_RE.fullmatch(nid):
            raise NotificationValidationError("id 格式无效")
        owner_filter = None
        if owner_plugin_id is not None:
            owner_filter = _require_clean_str(owner_plugin_id, "ownerPluginId", required=True, max_len=64)
            if not _OWNER_ID_RE.fullmatch(owner_filter):
                raise NotificationValidationError("ownerPluginId 格式无效")
        with self._lock:
            rec = self._items.get(nid)
            if rec is None or rec["status"] not in ACTIVE_NOTIFICATION_STATUSES:
                return False
            if owner_filter is not None and rec["ownerPluginId"] != owner_filter:
                return False
            # Memory-only lease renewal; zero disk writes.
            rec["lastHeartbeatAtMs"] = self._now_ms()
            return True

    def remove(self, notification_id: str, *, owner_plugin_id: str | None = None) -> bool:
        nid = _require_clean_str(notification_id, "id", required=True, max_len=96)
        if not _ID_RE.fullmatch(nid):
            raise NotificationValidationError("id 格式无效")
        owner_filter = None
        if owner_plugin_id is not None:
            owner_filter = _require_clean_str(owner_plugin_id, "ownerPluginId", required=True, max_len=64)
            if not _OWNER_ID_RE.fullmatch(owner_filter):
                raise NotificationValidationError("ownerPluginId 格式无效")
        with self._lock:
            rec = self._items.get(nid)
            if rec is None:
                return False
            if owner_filter is not None and rec["ownerPluginId"] != owner_filter:
                return False
            self._items.pop(nid, None)
            self._persist_locked()
            return True

    def dismiss(self, *, notification_id: str | None = None, clear_finished: bool = False) -> int:
        nid: str | None = None
        if notification_id is not None:
            nid = _require_clean_str(notification_id, "id", required=True, max_len=96)
            if not _ID_RE.fullmatch(nid):
                raise NotificationValidationError("id 格式无效")
        if nid is None and not clear_finished:
            raise NotificationValidationError("必须指定 id 或 clearFinished=true")

        with self._lock:
            if nid is not None:
                rec = self._items.get(nid)
                if rec is None:
                    return 0
                if rec["status"] in ACTIVE_NOTIFICATION_STATUSES:
                    raise NotificationActiveError("进行中的通知暂不可清除，请等待操作完成")
                if rec["dismissed"]:
                    return 0
                rec["dismissed"] = True
                self._persist_locked()
                return 1

            count = 0
            for rec in self._items.values():
                if rec["status"] not in ACTIVE_NOTIFICATION_STATUSES and not rec["dismissed"]:
                    rec["dismissed"] = True
                    count += 1
            if count > 0:
                self._persist_locked()
            return count

    def remove_by_owner(self, owner_plugin_id: str, *, ongoing_only: bool = False) -> int:
        owner = _require_clean_str(owner_plugin_id, "ownerPluginId", required=True, max_len=64)
        with self._lock:
            victims = [
                nid
                for nid, rec in self._items.items()
                if rec["ownerPluginId"] == owner
                and (not ongoing_only or rec["status"] in ACTIVE_NOTIFICATION_STATUSES)
            ]
            for nid in victims:
                self._items.pop(nid, None)
            if victims:
                self._persist_locked()
            return len(victims)

    def sync_hub_operation(self, op_view: dict[str, Any]) -> None:
        if not isinstance(op_view, dict):
            return
        if op_view.get("suppressNotification") is True:
            return
        kind = str(op_view.get("kind") or "").strip()
        if kind == "plugin_projection":
            return
        op_id = str(op_view.get("operationId") or "").strip()
        if not op_id or not _ID_RE.fullmatch(op_id):
            return
        notif_id = f"hub:op:{op_id}"
        error_code = str(op_view.get("errorCode") or "").strip()
        if error_code == "INSTALL_CANCELLED":
            self.remove(notif_id, owner_plugin_id="hub")
            return

        status = str(op_view.get("operationStatus") or "running").strip()
        if status not in VALID_NOTIFICATION_STATUSES:
            status = "running"
        target = str(op_view.get("target") or "").strip()
        raw_stage = str(op_view.get("stage") or "")
        display = format_hub_operation_display_text(
            kind=kind,
            target=target,
            title=op_view.get("title"),
            raw_stage=raw_stage,
            raw_detail=op_view.get("detail"),
        )
        if kind == "plugin_install":
            action_kind = (
                "hub_cancel_download"
                if (status in ACTIVE_NOTIFICATION_STATUSES and raw_stage == "downloading")
                else None
            )
            action_target = op_id if action_kind else None
        else:
            action_kind = None
            action_target = None

        now_ms = self._now_ms()
        started_ms = int(op_view.get("startedAtMs") or 0) or now_ms
        updated_ms = int(op_view.get("updatedAtMs") or 0) or started_ms
        raw_finished = op_view.get("finishedAtMs")
        finished_ms = int(raw_finished) if isinstance(raw_finished, (int, float)) else None

        if status in ("succeeded", "failed"):
            ref_ts = finished_ms if finished_ms is not None else updated_ms
            if ref_ts > 0 and (now_ms - ref_ts) > self._terminal_retention_ms:
                return

        payload: dict[str, Any] = {
            "id": notif_id,
            "ownerPluginId": "hub",
            "ownerLabel": display["ownerLabel"],
            "title": display["title"],
            "status": status,
            "stage": display["stage"],
            "progressMode": str(op_view.get("progressMode") or "indeterminate"),
            "percent": op_view.get("percent"),
            "detail": display["detail"],
            "error": op_view.get("error"),
            "actionKind": action_kind,
            "actionTarget": action_target,
            "testId": display["testId"],
            "leaseMs": None,
        }
        try:
            self._upsert_internal(
                payload,
                allow_unleased=True,
                explicit_created_ms=started_ms,
                explicit_updated_ms=updated_ms,
                explicit_finished_ms=finished_ms,
            )
        except NotificationValidationError:
            pass

    def run_gc(self, *, check_services: bool = True) -> int:
        owner_candidates: dict[str, tuple[bool, int]] = {}
        with self._lock:
            for rec in self._items.values():
                owner = rec["ownerPluginId"]
                if owner == "hub":
                    continue
                is_active = rec["status"] in ACTIVE_NOTIFICATION_STATUSES
                prev_active, prev_ts = owner_candidates.get(owner, (False, 0))
                owner_candidates[owner] = (prev_active or is_active, max(prev_ts, int(rec["updatedAtMs"])))

        # Probe outside self._lock so systemctl subprocess calls never block notification mutations.
        probe_results: dict[str, tuple[bool, bool | None]] = {}
        if self._owner_liveness_probe is not None and owner_candidates:
            for owner, (has_active, _ts) in owner_candidates.items():
                try:
                    probe_results[owner] = self._owner_liveness_probe(owner, check_services and has_active)
                except Exception:
                    continue

        removed_count = 0
        with self._lock:
            now_ms = self._now_ms()
            for nid in list(self._items.keys()):
                rec = self._items[nid]
                owner = rec["ownerPluginId"]
                if owner != "hub" and owner in probe_results:
                    is_installed, is_active = probe_results[owner]
                    snapshot_ts = owner_candidates.get(owner, (False, 0))[1]
                    if is_installed is False and rec["updatedAtMs"] <= snapshot_ts:
                        self._items.pop(nid, None)
                        removed_count += 1
                        continue
                    if (
                        rec["status"] in ACTIVE_NOTIFICATION_STATUSES
                        and is_active is False
                        and rec["updatedAtMs"] <= snapshot_ts
                    ):
                        self._items.pop(nid, None)
                        removed_count += 1
                        continue

                if rec["status"] in ACTIVE_NOTIFICATION_STATUSES and rec["leaseMs"] is not None:
                    if (now_ms - int(rec["lastHeartbeatAtMs"])) > int(rec["leaseMs"]):
                        self._items.pop(nid, None)
                        removed_count += 1
                        continue

            pruned = self._prune_locked(now_ms=now_ms)
            if removed_count > 0 or pruned:
                self._persist_locked()
        return removed_count

    def list_visible(self) -> list[dict[str, Any]]:
        self.run_gc(check_services=False)
        with self._lock:
            now_ms = self._now_ms()
            visible: list[dict[str, Any]] = []
            for rec in self._items.values():
                if rec["dismissed"]:
                    continue
                if rec["status"] in ("succeeded", "failed"):
                    ref_ts = rec["finishedAtMs"] if rec["finishedAtMs"] is not None else rec["updatedAtMs"]
                    if ref_ts > 0 and (now_ms - ref_ts) > self._terminal_retention_ms:
                        continue
                visible.append(rec)
            visible.sort(
                key=lambda rec: notification_sort_key(
                    rec,
                    active_statuses=ACTIVE_NOTIFICATION_STATUSES,
                )
            )
            return [build_notification_public_view(rec) for rec in visible]

    def start_gc_thread(self) -> None:
        if self._gc_thread is not None and self._gc_thread.is_alive():
            return
        self._gc_stop_event.clear()

        def _gc_loop() -> None:
            while not self._gc_stop_event.wait(self._gc_interval_sec):
                try:
                    self.run_gc(check_services=True)
                except Exception:
                    pass

        self._gc_thread = threading.Thread(
            target=_gc_loop,
            name="hub-notification-gc",
            daemon=True,
        )
        self._gc_thread.start()

    def stop_gc_thread(self) -> None:
        self._gc_stop_event.set()
        thread = self._gc_thread
        self._gc_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
