"""Stdlib-only asynchronous notification reporter for plugin backends.

This module intentionally has zero imports from the rest of ``hub`` so it can
be vendored verbatim into independent plugin bundles via ``vendorModules``.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import socket
import threading
import time
from pathlib import Path
from typing import Any
from collections.abc import Callable

DEFAULT_NOTIFICATION_SOCKET = "/run/xiaomi-plugin-hub/notifications.sock"
ACTIVE_STATUSES = frozenset({"queued", "running"})
TERMINAL_STATUSES = frozenset({"succeeded", "failed", "interrupted"})
STATELESS_STATUSES = frozenset({"notice"})
VALID_STATUSES = ACTIVE_STATUSES | TERMINAL_STATUSES | STATELESS_STATUSES
DEFAULT_ACTIVE_LEASE_MS = 180_000
DEFAULT_HEARTBEAT_INTERVAL_SEC = 30.0
DEFAULT_PROGRESS_MIN_INTERVAL_SEC = 1.0
DEFAULT_RETRY_BACKOFF_SEC = (1.0, 2.0, 5.0, 10.0, 15.0, 30.0, 30.0, 30.0)
DEFAULT_IO_TIMEOUT_SEC = 2.5

_ID_CLEAN_RE = re.compile(r"[^A-Za-z0-9:._-]")
_OWNER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

TransportFn = Callable[[str, dict[str, Any]], tuple[bool, dict[str, Any] | None]]


def _sanitize_notification_id(raw_id: str) -> str:
    return _ID_CLEAN_RE.sub("_", str(raw_id or "").strip())[:96]


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = DEFAULT_IO_TIMEOUT_SEC) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._socket_path)


def _send_http_post(
    action: str,
    payload: dict[str, Any],
    *,
    socket_path: str | None,
    tcp_address: tuple[str, int] | None,
    timeout_sec: float,
) -> tuple[bool, dict[str, Any] | None]:
    conn: http.client.HTTPConnection | None = None
    try:
        if tcp_address is not None:
            conn = http.client.HTTPConnection(tcp_address[0], int(tcp_address[1]), timeout=timeout_sec)
        else:
            if not socket_path or not hasattr(socket, "AF_UNIX"):
                return False, None
            conn = _UnixHTTPConnection(socket_path, timeout=timeout_sec)
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        conn.request(
            "POST",
            f"/internal/notifications/{action}",
            body=body,
            headers={
                "Host": "localhost",
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        raw = resp.read(8192)
        if not (200 <= resp.status < 300):
            return False, None
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict) or parsed.get("ok") is not True:
            return False, None
        return True, parsed
    except (OSError, http.client.HTTPException, TimeoutError, ValueError, UnicodeDecodeError):
        return False, None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


class HubNotificationReporter:
    """Coalescing, lease-renewing, non-blocking notification client for plugin services."""

    def __init__(
        self,
        owner_plugin_id: str,
        owner_label: str,
        *,
        socket_path: str | Path | None = None,
        tcp_address: tuple[str, int] | None = None,
        enabled: bool = True,
        heartbeat_interval_sec: float = DEFAULT_HEARTBEAT_INTERVAL_SEC,
        progress_min_interval_sec: float = DEFAULT_PROGRESS_MIN_INTERVAL_SEC,
        retry_backoff_sec: tuple[float, ...] = DEFAULT_RETRY_BACKOFF_SEC,
        io_timeout_sec: float = DEFAULT_IO_TIMEOUT_SEC,
        mono_clock: Callable[[], float] = time.monotonic,
        transport: TransportFn | None = None,
    ) -> None:
        cleaned_owner = str(owner_plugin_id or "").strip()
        if not _OWNER_ID_RE.fullmatch(cleaned_owner) or cleaned_owner == "hub":
            raise ValueError(f"Invalid plugin notification owner id: {owner_plugin_id!r}")
        self._owner_plugin_id = cleaned_owner
        self._owner_label = str(owner_label or cleaned_owner).strip()[:64] or cleaned_owner
        if socket_path is not None:
            self._socket_path: str | None = str(socket_path).strip() or None
        else:
            env_sock = os.environ.get("XMHUB_NOTIFICATION_SOCKET", "").strip()
            self._socket_path = env_sock or DEFAULT_NOTIFICATION_SOCKET
        self._tcp_address = tcp_address
        self._enabled = bool(enabled)
        self._heartbeat_interval_sec = max(0.05, float(heartbeat_interval_sec))
        self._progress_min_interval_sec = max(0.0, float(progress_min_interval_sec))
        self._retry_backoff_sec = tuple(max(0.01, float(v)) for v in retry_backoff_sec) or (1.0,)
        self._io_timeout_sec = max(0.1, float(io_timeout_sec))
        self._mono_clock = mono_clock
        self._transport = transport

        self._cond = threading.Condition()
        self._entries: dict[str, dict[str, Any]] = {}
        self._gen_seq = 0
        self._latest_gen: dict[str, int] = {}
        self._delivered_gen: dict[str, int] = {}
        self._thread: threading.Thread | None = None
        self._closing = False
        self._sending = False

    @staticmethod
    def _record_bounded_gen(
        store: dict[str, int],
        nid: str,
        gen: int,
        *,
        limit: int = 256,
    ) -> None:
        store.pop(nid, None)
        store[nid] = gen
        while len(store) > limit:
            store.pop(next(iter(store)))

    def _ensure_worker_locked(self) -> None:
        if self._thread is not None or not self._enabled or self._closing:
            return
        self._thread = threading.Thread(
            target=self._run,
            name=f"notif-reporter-{self._owner_plugin_id}",
            daemon=True,
        )
        self._thread.start()

    def _call_transport(self, action: str, payload: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
        if self._transport is not None:
            try:
                return self._transport(action, payload)
            except Exception:
                return False, None
        return _send_http_post(
            action,
            payload,
            socket_path=self._socket_path,
            tcp_address=self._tcp_address,
            timeout_sec=self._io_timeout_sec,
        )

    def upsert(
        self,
        notification_id: str,
        *,
        title: str,
        status: str,
        stage: str = "",
        progress_mode: str | None = None,
        percent: float | None = None,
        detail: str = "",
        error: str | None = None,
        test_id: str | None = None,
        lease_ms: int | None = None,
        link_action: dict[str, str] | None = None,
    ) -> int:
        if not self._enabled:
            return 0
        nid = _sanitize_notification_id(notification_id)
        if not nid:
            return 0
        clean_status = str(status or "").strip()
        if clean_status not in VALID_STATUSES:
            return 0
        clean_title = str(title or nid).strip()[:160] or nid
        clean_stage = str(stage or "").strip()[:120]
        clean_detail = str(detail or "").strip()[:320]
        clean_error = str(error).strip()[:400] if error else None
        clean_test_id = _sanitize_notification_id(test_id)[:96] if test_id else None

        pct_val: float | None = None
        if percent is not None and not isinstance(percent, bool):
            try:
                num = float(percent)
            except (TypeError, ValueError):
                num = math.nan
            if math.isfinite(num):
                pct_val = round(max(0.0, min(100.0, num)), 1)

        if progress_mode in ("determinate", "indeterminate"):
            eff_mode = progress_mode
        else:
            eff_mode = "determinate" if pct_val is not None else "indeterminate"
        if eff_mode == "determinate" and pct_val is None:
            eff_mode = "indeterminate"
        elif eff_mode == "indeterminate":
            pct_val = None

        eff_lease_ms: int | None = None
        if clean_status in ACTIVE_STATUSES:
            eff_lease_ms = DEFAULT_ACTIVE_LEASE_MS if lease_ms is None else int(lease_ms)

        payload: dict[str, Any] = {
            "id": nid,
            "ownerPluginId": self._owner_plugin_id,
            "ownerLabel": self._owner_label,
            "title": clean_title,
            "status": clean_status,
            "stage": clean_stage,
            "progressMode": eff_mode,
            "percent": pct_val,
            "detail": clean_detail,
            "error": clean_error,
            "testId": clean_test_id,
            "leaseMs": eff_lease_ms,
        }
        if link_action is not None:
            payload["linkAction"] = dict(link_action)

        now = self._mono_clock()
        with self._cond:
            if self._closing:
                return 0
            existing = self._entries.get(nid)
            immediate = (
                existing is None
                or existing["kind"] != "upsert"
                or existing["status"] != clean_status
                or existing["stage"] != clean_stage
                or clean_status not in ACTIVE_STATUSES
                or existing["last_sent_at"] is None
            )
            last_sent_at = (
                existing["last_sent_at"]
                if existing is not None and existing["kind"] == "upsert"
                else None
            )
            last_hb_at = (
                existing["last_hb_at"]
                if existing is not None and existing["kind"] == "upsert"
                else None
            )
            in_backoff = (
                existing is not None
                and existing["kind"] == "upsert"
                and bool(existing["dirty"])
                and int(existing["attempts"]) > 0
            )
            base_due_at = (
                now
                if immediate
                else max(now, float(last_sent_at) + self._progress_min_interval_sec)
            )
            if in_backoff and clean_status in ACTIVE_STATUSES:
                attempts = int(existing["attempts"])
                due_at = max(base_due_at, float(existing["due_at"]))
            else:
                attempts = 0
                due_at = base_due_at
            self._gen_seq += 1
            gen = self._gen_seq
            self._record_bounded_gen(self._latest_gen, nid, gen)
            self._entries[nid] = {
                "kind": "upsert",
                "payload": payload,
                "status": clean_status,
                "stage": clean_stage,
                "gen": gen,
                "dirty": True,
                "due_at": due_at,
                "last_sent_at": last_sent_at,
                "last_hb_at": last_hb_at,
                "attempts": attempts,
            }
            self._ensure_worker_locked()
            self._cond.notify_all()
            return gen

    def remove(self, notification_id: str) -> int:
        if not self._enabled:
            return 0
        nid = _sanitize_notification_id(notification_id)
        if not nid:
            return 0
        now = self._mono_clock()
        with self._cond:
            if self._closing:
                return 0
            self._gen_seq += 1
            gen = self._gen_seq
            self._record_bounded_gen(self._latest_gen, nid, gen)
            self._entries[nid] = {
                "kind": "remove",
                "payload": {"id": nid, "ownerPluginId": self._owner_plugin_id},
                "status": "remove",
                "stage": "",
                "gen": gen,
                "dirty": True,
                "due_at": now,
                "last_sent_at": None,
                "last_hb_at": None,
                "attempts": 0,
            }
            self._ensure_worker_locked()
            self._cond.notify_all()
            return gen

    def report_operation(
        self,
        op: dict[str, Any],
        *,
        id_prefix: str,
        test_id: str | None = None,
        test_id_map: dict[str, str] | None = None,
        lease_ms: int | None = None,
    ) -> int:
        if not self._enabled or not isinstance(op, dict):
            return 0
        raw_op_id = str(op.get("operationId") or "").strip()
        if not raw_op_id:
            return 0
        safe_op_id = _sanitize_notification_id(raw_op_id)
        nid = f"{id_prefix}:{safe_op_id}"[:96]
        kind = str(op.get("kind") or "").strip()
        status = str(op.get("operationStatus") or op.get("status") or "running").strip()
        title = str(op.get("title") or op.get("target") or kind or "后台任务").strip()
        mapped_test_id = test_id_map.get(kind, test_id) if test_id_map else test_id
        return self.upsert(
            nid,
            title=title,
            status=status,
            stage=str(op.get("stage") or ""),
            progress_mode=op.get("progressMode") if isinstance(op.get("progressMode"), str) else None,
            percent=op.get("percent"),
            detail=str(op.get("detail") or ""),
            error=str(op.get("error") or "") or None,
            test_id=mapped_test_id,
            lease_ms=lease_ms,
        )

    def _pick_next_task_locked(
        self,
        now: float,
    ) -> tuple[tuple[str, str, int, dict[str, Any]] | None, float | None]:
        """Select the next ready task or return how long to sleep until the next deadline."""
        if self._closing:
            for nid, entry in self._entries.items():
                if entry["dirty"]:
                    return (
                        nid,
                        str(entry["kind"]),
                        int(entry["gen"]),
                        dict(entry["payload"]),
                    ), None
            return None, 0.0

        best_task: tuple[int, float, str, str, int, dict[str, Any]] | None = None
        next_deadline: float | None = None

        for nid, entry in self._entries.items():
            if entry["dirty"]:
                due = float(entry["due_at"])
                if due <= now:
                    priority = 0 if (entry["kind"] == "remove" or entry["status"] not in ACTIVE_STATUSES) else 1
                    candidate = (priority, due, nid, str(entry["kind"]), int(entry["gen"]), dict(entry["payload"]))
                    if best_task is None or (candidate[0], candidate[1], candidate[2]) < (
                        best_task[0],
                        best_task[1],
                        best_task[2],
                    ):
                        best_task = candidate
                else:
                    if next_deadline is None or due < next_deadline:
                        next_deadline = due
            elif entry["status"] in ACTIVE_STATUSES:
                hb_due = float(entry["last_hb_at"] or 0.0) + self._heartbeat_interval_sec
                if hb_due <= now:
                    candidate = (
                        2,
                        hb_due,
                        nid,
                        "heartbeat",
                        int(entry["gen"]),
                        {"id": nid, "ownerPluginId": self._owner_plugin_id},
                    )
                    if best_task is None or (candidate[0], candidate[1], candidate[2]) < (
                        best_task[0],
                        best_task[1],
                        best_task[2],
                    ):
                        best_task = candidate
                else:
                    if next_deadline is None or hb_due < next_deadline:
                        next_deadline = hb_due

        if best_task is not None:
            _, _, nid, action, gen, payload = best_task
            return (nid, action, gen, payload), None
        if next_deadline is None:
            return None, None
        return None, max(0.01, next_deadline - now)

    def _run(self) -> None:
        while True:
            with self._cond:
                while True:
                    now = self._mono_clock()
                    task, wait_sec = self._pick_next_task_locked(now)
                    if task is not None:
                        self._sending = True
                        break
                    if self._closing:
                        self._sending = False
                        self._cond.notify_all()
                        return
                    self._sending = False
                    self._cond.notify_all()
                    self._cond.wait(timeout=wait_sec)

            nid, action, sent_gen, payload = task
            ok, resp = self._call_transport(action, payload)
            done_at = self._mono_clock()

            with self._cond:
                self._sending = False
                cur = self._entries.get(nid)
                if cur is not None and int(cur["gen"]) == sent_gen:
                    if action == "heartbeat":
                        if ok and isinstance(resp, dict) and resp.get("alive") is True:
                            cur["last_hb_at"] = done_at
                            cur["attempts"] = 0
                        elif self._closing:
                            self._entries.pop(nid, None)
                        elif ok and isinstance(resp, dict) and resp.get("alive") is False:
                            # Hub lost the active notification (e.g., after restart); re-push snapshot immediately.
                            cur["dirty"] = True
                            cur["due_at"] = done_at
                            cur["attempts"] = 0
                        else:
                            cur["dirty"] = True
                            idx = min(int(cur["attempts"]), len(self._retry_backoff_sec) - 1)
                            cur["attempts"] = int(cur["attempts"]) + 1
                            cur["due_at"] = done_at + self._retry_backoff_sec[idx]
                    elif ok:
                        self._record_bounded_gen(self._delivered_gen, nid, sent_gen)
                        if action == "remove" or cur["status"] not in ACTIVE_STATUSES:
                            self._entries.pop(nid, None)
                        else:
                            cur["dirty"] = False
                            cur["last_sent_at"] = done_at
                            cur["last_hb_at"] = done_at
                            cur["attempts"] = 0
                    else:
                        if self._closing:
                            self._entries.pop(nid, None)
                        elif cur["status"] in ACTIVE_STATUSES:
                            idx = min(int(cur["attempts"]), len(self._retry_backoff_sec) - 1)
                            cur["attempts"] = int(cur["attempts"]) + 1
                            cur["due_at"] = done_at + self._retry_backoff_sec[idx]
                        else:
                            attempt = int(cur["attempts"])
                            if attempt >= len(self._retry_backoff_sec):
                                self._entries.pop(nid, None)
                            else:
                                cur["attempts"] = attempt + 1
                                cur["due_at"] = done_at + self._retry_backoff_sec[attempt]
                elif cur is not None and not ok and action == "upsert":
                    if (
                        not self._closing
                        and cur["kind"] == "upsert"
                        and cur["status"] in ACTIVE_STATUSES
                        and bool(cur["dirty"])
                    ):
                        idx = min(int(cur["attempts"]), len(self._retry_backoff_sec) - 1)
                        cur["attempts"] = int(cur["attempts"]) + 1
                        cur["due_at"] = max(float(cur["due_at"]), done_at + self._retry_backoff_sec[idx])
                self._cond.notify_all()

    def wait_delivered(
        self,
        notification_id: str,
        timeout: float = 1.5,
        *,
        target_gen: int | None = None,
    ) -> bool:
        if not self._enabled:
            return True
        nid = _sanitize_notification_id(notification_id)
        if not nid:
            return True
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            expected = (
                int(target_gen)
                if target_gen is not None
                else int(self._latest_gen.get(nid, 0))
            )
            if expected <= 0:
                return False
            while True:
                if self._delivered_gen.get(nid, 0) >= expected:
                    return True
                if nid not in self._entries:
                    return False
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._cond.wait(timeout=rem)

    def flush(self, timeout: float = 1.5) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while True:
                has_dirty = any(entry["dirty"] for entry in self._entries.values())
                if not has_dirty and not self._sending:
                    return True
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._cond.wait(timeout=rem)

    def close(self, timeout: float = 1.5) -> None:
        with self._cond:
            self._closing = True
            thread = self._thread
            self._cond.notify_all()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, float(timeout)))
