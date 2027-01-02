"""Centralized backend notification lifecycle manager, lease GC, and persistence for Hub."""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import re
import socket
import socketserver
import stat
import struct
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from collections.abc import Callable
from urllib.parse import unquote

from .security import (
    atomic_write_private_bytes,
    ensure_private_dir,
    prepare_unix_socket_path,
    read_private_json,
)

try:
    from . import log_utils
except ImportError:  # pragma: no cover - optional when notifications.py is isolated
    log_utils = None  # type: ignore[assignment]

MAX_RETAINED_NOTIFICATIONS = 64
TERMINAL_RETENTION_MS = 24 * 60 * 60 * 1000
DEFAULT_LEASE_MS = 90_000
MIN_LEASE_MS = 15_000
MAX_LEASE_MS = 600_000
GC_INTERVAL_SEC = 30.0
DEFAULT_INTERNAL_NOTIFICATION_SOCKET = "/run/xiaomi-plugin-hub/notifications.sock"
_INTERNAL_ALLOWED_UPSERT_KEYS = frozenset({
    "id",
    "ownerPluginId",
    "ownerLabel",
    "title",
    "status",
    "stage",
    "progressMode",
    "percent",
    "detail",
    "error",
    "linkAction",
    "testId",
    "leaseMs",
})
_INTERNAL_ALLOWED_HEARTBEAT_KEYS = frozenset({"id", "ownerPluginId"})
_INTERNAL_ALLOWED_REMOVE_KEYS = frozenset({"id", "ownerPluginId"})
_INTERNAL_MAX_UPSERT_BYTES = 8192
_INTERNAL_MAX_CONTROL_BYTES = 2048

ACTIVE_NOTIFICATION_STATUSES = frozenset({"queued", "running"})
TERMINAL_NOTIFICATION_STATUSES = frozenset({"succeeded", "failed", "interrupted"})
STATELESS_NOTIFICATION_STATUSES = frozenset({"notice"})
VALID_NOTIFICATION_STATUSES = (
    ACTIVE_NOTIFICATION_STATUSES
    | TERMINAL_NOTIFICATION_STATUSES
    | STATELESS_NOTIFICATION_STATUSES
)
VALID_PROGRESS_MODES = frozenset({"determinate", "indeterminate"})
ACTIVE_ACTION_KINDS = frozenset({"hub_cancel_download", "hub_cancel_batch_update"})
RECOVERY_ACTION_KINDS = frozenset({"hub_open_update_center"})
VALID_ACTION_KINDS = ACTIVE_ACTION_KINDS | RECOVERY_ACTION_KINDS

_ID_RE = re.compile(r"^[A-Za-z0-9:._-]{1,96}$")
_OWNER_ID_RE = re.compile(r"^(?:hub|[a-z0-9][a-z0-9-]{0,63})$")
_CONTROL_OR_UNSAFE_RE = re.compile(r'[\x00-\x1f\x7f\\<>"]')

_INSTALL_STAGE_TEXT = {
    "queued": "正在准备",
    "downloading": "正在下载",
    "installing": "正在安装",
}


class NotificationValidationError(ValueError):
    """Raised when incoming notification payload fails schema or safety checks."""


class NotificationActiveError(Exception):
    """Raised when a caller attempts to dismiss an active (queued/running) notification."""


OwnerLivenessProbe = Callable[[str, bool], tuple[bool, bool | None]]


def _require_clean_str(
    value: Any,
    field: str,
    *,
    required: bool = False,
    max_len: int = 256,
    default: str = "",
) -> str:
    if value is None:
        if required:
            raise NotificationValidationError(f"缺少字段 {field}")
        return default
    if not isinstance(value, str):
        raise NotificationValidationError(f"字段 {field} 必须为字符串")
    cleaned = value.strip()
    if required and not cleaned:
        raise NotificationValidationError(f"字段 {field} 不能为空")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


def _validate_safe_same_origin_href(raw_href: Any) -> str:
    if not isinstance(raw_href, str):
        raise NotificationValidationError("linkAction.href 必须为字符串")
    href = raw_href.strip()
    if not href or len(href) > 512:
        raise NotificationValidationError("linkAction.href 长度无效")
    if _CONTROL_OR_UNSAFE_RE.search(href):
        raise NotificationValidationError("linkAction.href 包含非法字符")
    if not href.startswith("/") or href.startswith("//"):
        raise NotificationValidationError("linkAction.href 必须为同源绝对路径")
    path_part = href.split("?", 1)[0].split("#", 1)[0]
    try:
        decoded_path = unquote(path_part)
    except Exception as exc:
        raise NotificationValidationError("linkAction.href 编码无效") from exc
    if "\\" in decoded_path or ".." in path_part.split("/") or ".." in decoded_path.split("/"):
        raise NotificationValidationError("linkAction.href 不允许包含路径穿越片段")
    return href


def _validate_link_action(raw: Any) -> dict[str, str] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise NotificationValidationError("linkAction 必须为对象")
    allowed = {"label", "href", "download"}
    extra = set(raw.keys()) - allowed
    if extra:
        raise NotificationValidationError(f"linkAction 包含未授权字段: {', '.join(sorted(extra))}")
    label = _require_clean_str(raw.get("label"), "linkAction.label", required=True, max_len=48)
    href = _validate_safe_same_origin_href(raw.get("href"))
    out: dict[str, str] = {"label": label, "href": href}
    if "download" in raw and raw["download"] is not None:
        dl = _require_clean_str(raw.get("download"), "linkAction.download", required=False, max_len=128)
        if dl:
            if "/" in dl or "\\" in dl or _CONTROL_OR_UNSAFE_RE.search(dl):
                raise NotificationValidationError("linkAction.download 文件名无效")
            out["download"] = dl
    return out


def _normalize_lease_ms(
    raw_lease: Any,
    *,
    has_key: bool,
    status: str,
    allow_unleased: bool,
) -> int | None:
    if status not in ACTIVE_NOTIFICATION_STATUSES:
        return None
    if not has_key or raw_lease is None:
        return None if allow_unleased else DEFAULT_LEASE_MS
    if isinstance(raw_lease, bool) or not isinstance(raw_lease, (int, float)) or not math.isfinite(raw_lease):
        raise NotificationValidationError("leaseMs 必须为有限数字")
    return max(MIN_LEASE_MS, min(MAX_LEASE_MS, int(raw_lease)))


def _parse_notification_fields(
    raw: dict[str, Any],
    *,
    allow_unleased: bool | None = None,
    strict_progress: bool = True,
) -> dict[str, Any]:
    nid = _require_clean_str(raw.get("id"), "id", required=True, max_len=96)
    if not _ID_RE.fullmatch(nid):
        raise NotificationValidationError("id 格式无效")
    owner_id = _require_clean_str(raw.get("ownerPluginId"), "ownerPluginId", required=True, max_len=64)
    if not _OWNER_ID_RE.fullmatch(owner_id):
        raise NotificationValidationError("ownerPluginId 格式无效")
    default_owner_label = "插件中心" if owner_id == "hub" else owner_id
    owner_label = (
        _require_clean_str(
            raw.get("ownerLabel"),
            "ownerLabel",
            required=False,
            max_len=64,
            default=default_owner_label,
        )
        or default_owner_label
    )
    title = _require_clean_str(raw.get("title"), "title", required=True, max_len=160)
    status = _require_clean_str(raw.get("status"), "status", required=True, max_len=32)
    if status not in VALID_NOTIFICATION_STATUSES:
        raise NotificationValidationError("status 无效")
    stage = _require_clean_str(raw.get("stage"), "stage", required=False, max_len=120, default="")
    detail = _require_clean_str(raw.get("detail"), "detail", required=False, max_len=320, default="")
    error = _require_clean_str(raw.get("error"), "error", required=False, max_len=400, default="") or None

    if status in STATELESS_NOTIFICATION_STATUSES:
        progress_mode = "indeterminate"
        pct_val = None
    else:
        pct_raw = raw.get("percent")
        pct_val = None
        if pct_raw is not None:
            if isinstance(pct_raw, bool) or not isinstance(pct_raw, (int, float)) or not math.isfinite(pct_raw):
                if strict_progress:
                    raise NotificationValidationError("percent 必须为有限数字")
            else:
                pct_val = round(max(0.0, min(100.0, float(pct_raw))), 1)

        raw_mode = raw.get("progressMode")
        if raw_mode is not None:
            if not isinstance(raw_mode, str) or raw_mode not in VALID_PROGRESS_MODES:
                if strict_progress:
                    raise NotificationValidationError("progressMode 无效")
                progress_mode = "determinate" if pct_val is not None else "indeterminate"
            else:
                progress_mode = raw_mode
        else:
            progress_mode = "determinate" if pct_val is not None else "indeterminate"
        if progress_mode == "determinate" and pct_val is None:
            progress_mode = "indeterminate"
        elif progress_mode == "indeterminate":
            pct_val = None

    action_kind: str | None = None
    action_target: str | None = None
    action_kind_raw = raw.get("actionKind")
    if action_kind_raw is not None:
        ak = _require_clean_str(action_kind_raw, "actionKind", required=True, max_len=48)
        if ak not in VALID_ACTION_KINDS:
            raise NotificationValidationError("actionKind 不受支持")
        at = _require_clean_str(raw.get("actionTarget"), "actionTarget", required=True, max_len=96)
        if not _ID_RE.fullmatch(at):
            raise NotificationValidationError("actionTarget 格式无效")
        if (ak in ACTIVE_ACTION_KINDS and status in ACTIVE_NOTIFICATION_STATUSES) or (
            ak in RECOVERY_ACTION_KINDS and status in ("failed", "interrupted")
        ):
            action_kind = ak
            action_target = at

    link_action = _validate_link_action(raw.get("linkAction"))

    test_id: str | None = None
    test_id_raw = raw.get("testId")
    if test_id_raw is not None:
        tid = _require_clean_str(test_id_raw, "testId", required=False, max_len=96)
        if tid:
            if not _ID_RE.fullmatch(tid):
                raise NotificationValidationError("testId 格式无效")
            test_id = tid

    effective_allow_unleased = (owner_id == "hub") if allow_unleased is None else allow_unleased
    lease_ms = _normalize_lease_ms(
        raw.get("leaseMs"),
        has_key="leaseMs" in raw,
        status=status,
        allow_unleased=effective_allow_unleased,
    )
    return {
        "id": nid,
        "ownerPluginId": owner_id,
        "ownerLabel": owner_label,
        "title": title,
        "status": status,
        "stage": stage,
        "progressMode": progress_mode,
        "percent": pct_val,
        "detail": detail,
        "error": error,
        "actionKind": action_kind,
        "actionTarget": action_target,
        "linkAction": link_action,
        "testId": test_id,
        "leaseMs": lease_ms,
    }


def build_notification_public_view(rec: dict[str, Any]) -> dict[str, Any]:
    view: dict[str, Any] = {
        "id": str(rec["id"]),
        "ownerPluginId": str(rec["ownerPluginId"]),
        "ownerLabel": str(rec["ownerLabel"]),
        "title": str(rec["title"]),
        "status": str(rec["status"]),
        "stage": str(rec.get("stage") or ""),
        "progressMode": str(rec.get("progressMode") or "indeterminate"),
        "percent": rec.get("percent"),
        "detail": str(rec.get("detail") or ""),
        "error": rec.get("error"),
        "actionKind": rec.get("actionKind"),
        "actionTarget": rec.get("actionTarget"),
        "linkAction": copy.deepcopy(rec["linkAction"]) if rec.get("linkAction") is not None else None,
        "testId": rec.get("testId"),
        "leaseMs": rec.get("leaseMs"),
        "createdAtMs": int(rec["createdAtMs"]),
        "updatedAtMs": int(rec["updatedAtMs"]),
        "finishedAtMs": rec.get("finishedAtMs"),
    }
    return view


def _record_sort_key(rec: dict[str, Any]) -> tuple[int, int, int]:
    is_active = rec["status"] in ACTIVE_NOTIFICATION_STATUSES
    return (0 if is_active else 1, -int(rec["updatedAtMs"]), -int(rec["createdAtMs"]))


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
        on_terminal_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._state_file = state_file
        self._owner_liveness_probe = owner_liveness_probe
        self._wall_clock = wall_clock
        self._max_retained = max(8, int(max_retained))
        self._terminal_retention_ms = max(1_000, int(terminal_retention_ms))
        self._gc_interval_sec = max(0.05, float(gc_interval_sec))
        self._on_terminal_event = on_terminal_event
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
        emit_dispatch: bool = True,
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
            view = build_notification_public_view(rec)
            should_dispatch = (
                emit_dispatch
                and self._on_terminal_event is not None
                and status in TERMINAL_NOTIFICATION_STATUSES
                and (existing is None or prev_status != status)
            )
        if should_dispatch and self._on_terminal_event is not None:
            try:
                self._on_terminal_event(view)
            except Exception:
                pass
        return view

    def upsert(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._upsert_internal(payload, allow_unleased=False)

    def upsert_hub_notification(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Publish or update a Hub-owned unleased notification (e.g. batch update aggregate)."""
        hub_payload = {
            **payload,
            "ownerPluginId": "hub",
            "ownerLabel": str(payload.get("ownerLabel") or "插件中心"),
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

    def sync_hub_operation(self, op_view: dict[str, Any], *, suppress_dispatch: bool = False) -> None:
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
        raw_detail = str(op_view.get("detail") or "")
        if kind == "plugin_install":
            stage = _INSTALL_STAGE_TEXT.get(raw_stage, raw_stage)
            detail = "" if raw_detail in _INSTALL_STAGE_TEXT else raw_detail
            action_kind = (
                "hub_cancel_download"
                if (status in ACTIVE_NOTIFICATION_STATUSES and raw_stage == "downloading")
                else None
            )
            action_target = op_id if action_kind else None
        else:
            stage = raw_stage
            detail = raw_detail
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
            "ownerLabel": "插件中心",
            "title": str(op_view.get("title") or target or kind or "后台任务"),
            "status": status,
            "stage": stage,
            "progressMode": str(op_view.get("progressMode") or "indeterminate"),
            "percent": op_view.get("percent"),
            "detail": detail,
            "error": op_view.get("error"),
            "actionKind": action_kind,
            "actionTarget": action_target,
            "testId": f"hub-operation-card-{target or kind}",
            "leaseMs": None,
        }
        try:
            self._upsert_internal(
                payload,
                allow_unleased=True,
                explicit_created_ms=started_ms,
                explicit_updated_ms=updated_ms,
                explicit_finished_ms=finished_ms,
                emit_dispatch=not suppress_dispatch,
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
            visible.sort(key=_record_sort_key)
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


def _check_internal_peer_cred(sock: socket.socket) -> bool:
    """Verify Unix socket peer UID is root or the Hub process EUID on Linux."""
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is None or not hasattr(os, "geteuid"):
        return True
    try:
        cred_size = struct.calcsize("3i")
        raw = sock.getsockopt(socket.SOL_SOCKET, so_peercred, cred_size)
        _pid, peer_uid, _peer_gid = struct.unpack("3i", raw)
    except OSError:
        return False
    return peer_uid == 0 or peer_uid == os.geteuid()


class _InternalNotificationHandler(BaseHTTPRequestHandler):
    server_version = "HubInternalNotifications/1"

    @property
    def notif_server(self) -> InternalNotificationServer:
        return self.server  # type: ignore[return-value]

    def address_string(self) -> str:
        addr = getattr(self, "client_address", None)
        if isinstance(addr, tuple) and addr:
            return str(addr[0])
        return "unix"

    def log_message(self, format_str: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except OSError:
            self.close_connection = True

    def _drain_small_body(self, max_bytes: int = 8192) -> None:
        if self.headers.get_all("Transfer-Encoding"):
            self.close_connection = True
            return
        cl_values = self.headers.get_all("Content-Length") or []
        if not cl_values:
            return
        if len(cl_values) != 1:
            self.close_connection = True
            return
        raw_cl = cl_values[0].strip()
        if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
            self.close_connection = True
            return
        try:
            remaining = min(max_bytes, int(raw_cl))
            if remaining > 0:
                self.rfile.read(remaining)
        except (OSError, ValueError):
            self.close_connection = True

    def _read_strict_json(
        self,
        *,
        max_bytes: int,
        allowed_keys: frozenset[str],
    ) -> dict[str, Any]:
        if self.headers.get_all("Transfer-Encoding"):
            self.close_connection = True
            raise NotificationValidationError("不支持分块传输请求体")
        cl_values = self.headers.get_all("Content-Length") or []
        if len(cl_values) != 1:
            self.close_connection = True
            raise NotificationValidationError("请求长度头无效")
        raw_cl = cl_values[0].strip()
        if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
            self.close_connection = True
            raise NotificationValidationError("请求长度头格式无效")
        length = int(raw_cl)
        if length <= 0 or length > max_bytes:
            if length > 0:
                self._drain_small_body(max_bytes=16384)
            self.close_connection = True
            raise NotificationValidationError("请求体大小超出限制")
        raw_bytes = self.rfile.read(length)
        if len(raw_bytes) != length:
            self.close_connection = True
            raise NotificationValidationError("请求体不完整")
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise NotificationValidationError("请求体不是有效 JSON") from exc
        if not isinstance(parsed, dict):
            raise NotificationValidationError("请求体必须为 JSON 对象")
        extra = set(parsed.keys()) - allowed_keys
        if extra:
            raise NotificationValidationError(f"包含未授权字段: {', '.join(sorted(extra))}")
        return parsed

    def _authorize_peer(self) -> bool:
        if self.notif_server.is_unix_socket and not _check_internal_peer_cred(self.connection):
            self._drain_small_body()
            self._send_json(
                int(HTTPStatus.FORBIDDEN),
                {"ok": False, "errorCode": "FORBIDDEN_PEER", "error": "仅允许本机 root 或同 UID 进程访问"},
            )
            return False
        return True

    def _reject_method(self) -> None:
        self._drain_small_body()
        self._send_json(
            int(HTTPStatus.METHOD_NOT_ALLOWED),
            {"ok": False, "errorCode": "METHOD_NOT_ALLOWED", "error": "仅支持 POST 请求"},
        )

    def do_GET(self) -> None:
        self._reject_method()

    def do_HEAD(self) -> None:
        self._reject_method()

    def do_PUT(self) -> None:
        self._reject_method()

    def do_DELETE(self) -> None:
        self._reject_method()

    def do_PATCH(self) -> None:
        self._reject_method()

    def do_POST(self) -> None:
        if not self._authorize_peer():
            return
        path = self.path.split("?", 1)[0]
        if path not in (
            "/internal/notifications/upsert",
            "/internal/notifications/heartbeat",
            "/internal/notifications/remove",
        ):
            self._drain_small_body()
            self._send_json(
                int(HTTPStatus.NOT_FOUND),
                {"ok": False, "errorCode": "NOT_FOUND", "error": "not found"},
            )
            return

        center = self.notif_server.center
        try:
            if path == "/internal/notifications/upsert":
                body = self._read_strict_json(
                    max_bytes=_INTERNAL_MAX_UPSERT_BYTES,
                    allowed_keys=_INTERNAL_ALLOWED_UPSERT_KEYS,
                )
                owner_id = _require_clean_str(
                    body.get("ownerPluginId"),
                    "ownerPluginId",
                    required=True,
                    max_len=64,
                )
                if owner_id == "hub":
                    self._send_json(
                        int(HTTPStatus.FORBIDDEN),
                        {
                            "ok": False,
                            "errorCode": "FORBIDDEN_OWNER",
                            "error": "内部插件通道不允许使用 hub 作为发布者",
                        },
                    )
                    return
                item = center.upsert(body)
                self._send_json(
                    int(HTTPStatus.OK),
                    {
                        "ok": True,
                        "notification": item,
                        "serverNowMs": center.now_ms(),
                    },
                )
                return

            if path == "/internal/notifications/heartbeat":
                body = self._read_strict_json(
                    max_bytes=_INTERNAL_MAX_CONTROL_BYTES,
                    allowed_keys=_INTERNAL_ALLOWED_HEARTBEAT_KEYS,
                )
                nid = _require_clean_str(body.get("id"), "id", required=True, max_len=96)
                owner_id = _require_clean_str(
                    body.get("ownerPluginId"),
                    "ownerPluginId",
                    required=True,
                    max_len=64,
                )
                if owner_id == "hub":
                    self._send_json(
                        int(HTTPStatus.FORBIDDEN),
                        {
                            "ok": False,
                            "errorCode": "FORBIDDEN_OWNER",
                            "error": "内部插件通道不允许使用 hub 作为发布者",
                        },
                    )
                    return
                alive = center.heartbeat(nid, owner_plugin_id=owner_id)
                self._send_json(int(HTTPStatus.OK), {"ok": True, "alive": alive})
                return

            body = self._read_strict_json(
                max_bytes=_INTERNAL_MAX_CONTROL_BYTES,
                allowed_keys=_INTERNAL_ALLOWED_REMOVE_KEYS,
            )
            nid = _require_clean_str(body.get("id"), "id", required=True, max_len=96)
            owner_id = _require_clean_str(
                body.get("ownerPluginId"),
                "ownerPluginId",
                required=True,
                max_len=64,
            )
            if owner_id == "hub":
                self._send_json(
                    int(HTTPStatus.FORBIDDEN),
                    {
                        "ok": False,
                        "errorCode": "FORBIDDEN_OWNER",
                        "error": "内部插件通道不允许使用 hub 作为发布者",
                    },
                )
                return
            removed = center.remove(nid, owner_plugin_id=owner_id)
            self._send_json(int(HTTPStatus.OK), {"ok": True, "removed": removed})
        except NotificationValidationError as exc:
            self._send_json(
                int(HTTPStatus.BAD_REQUEST),
                {"ok": False, "errorCode": "INVALID_NOTIFICATION", "error": str(exc)},
            )
        except Exception:
            self._send_json(
                int(HTTPStatus.INTERNAL_SERVER_ERROR),
                {"ok": False, "errorCode": "INTERNAL_ERROR", "error": "处理通知请求失败"},
            )


class InternalNotificationServer(ThreadingHTTPServer):
    """Private 0600 Unix-socket (or loopback TCP in tests) endpoint for plugin backend reporters."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        address: str | Path | tuple[str, int],
        center: NotificationCenter,
        *,
        logger: logging.Logger | None = None,
        max_concurrent_requests: int = 16,
        request_timeout_sec: float = 5.0,
    ) -> None:
        self.center = center
        self.logger = logger
        self.max_concurrent_requests = max(1, int(max_concurrent_requests))
        self.request_timeout_sec = max(1.0, float(request_timeout_sec))
        self._request_slots = threading.BoundedSemaphore(self.max_concurrent_requests)
        self._bound_unix_socket = False
        self._bound_socket_identity: tuple[int, int] | None = None
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()
        self._stopped = False

        if isinstance(address, (str, Path)):
            if not hasattr(socket, "AF_UNIX"):
                raise RuntimeError("AF_UNIX sockets are not supported on this platform")
            self.is_unix_socket = True
            self.socket_path: Path | None = Path(address)
            self.address_family = getattr(socket, "AF_UNIX")
            bind_addr: Any = str(self.socket_path)
        else:
            self.is_unix_socket = False
            self.socket_path = None
            bind_addr = address
        super().__init__(bind_addr, _InternalNotificationHandler)

    def server_bind(self) -> None:
        if self.is_unix_socket and self.socket_path is not None:
            prepare_unix_socket_path(self.socket_path, socket_group="", manage_existing_dir=False)
            old_umask = os.umask(0o177)
            try:
                socketserver.TCPServer.server_bind(self)
                self._bound_unix_socket = True
                try:
                    st_bound = os.lstat(self.socket_path)
                    self._bound_socket_identity = (int(st_bound.st_dev), int(st_bound.st_ino))
                except OSError:
                    self._bound_socket_identity = None
            finally:
                os.umask(old_umask)
            try:
                os.chmod(self.socket_path, 0o600)
            except OSError:
                pass
            self.server_name = "localhost"
            self.server_port = 0
        else:
            super().server_bind()

    def get_request(self) -> tuple[Any, tuple[str, int]]:
        sock, addr = super().get_request()
        if not isinstance(addr, tuple) or len(addr) < 2:
            addr = ("unix", 0)
        return sock, addr

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._request_slots.acquire(blocking=False):
            try:
                request.close()
            except OSError:
                pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._request_slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            try:
                request.settimeout(self.request_timeout_sec)
            except OSError:
                pass
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopped = False
            self._thread = threading.Thread(
                target=self.serve_forever,
                name="hub-internal-notifications",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lifecycle_lock:
            if self._stopped:
                return
            self._stopped = True
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            try:
                self.shutdown()
            except Exception:
                pass
            thread.join(timeout=2.0)
        self.server_close()

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            if self.socket_path is not None and self._bound_unix_socket:
                self._bound_unix_socket = False
                try:
                    st = os.lstat(self.socket_path)
                    if stat.S_ISSOCK(st.st_mode) and (
                        self._bound_socket_identity is None
                        or (int(st.st_dev), int(st.st_ino)) == self._bound_socket_identity
                    ):
                        self.socket_path.unlink()
                except OSError:
                    pass
