"""Shared streaming progress parsers, conflict exceptions, and eMMC-safe operation state helpers."""

from __future__ import annotations

import codecs
import copy
import json
import logging
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any
from collections.abc import Callable, Iterable, Mapping

from .security import (
    SecurityBoundaryError,
    atomic_write_private_bytes,
    ensure_private_dir,
    read_private_json,
)

try:
    from . import log_utils
except ImportError:  # pragma: no cover - optional when operations.py is isolated
    log_utils = None  # type: ignore[assignment]

ACTIVE_OP_STATUSES = frozenset({"queued", "running"})
TERMINAL_OP_STATUSES = frozenset({"succeeded", "failed", "interrupted"})

_SIZE_UNIT_MULT = {
    "B": 1.0,
    "KB": 1000.0,
    "MB": 1000.0 ** 2,
    "GB": 1000.0 ** 3,
    "TB": 1000.0 ** 4,
    "KIB": 1024.0,
    "MIB": 1024.0 ** 2,
    "GIB": 1024.0 ** 3,
    "TIB": 1024.0 ** 4,
}

_DOCKER_LAYER_LINE_RE = re.compile(
    r"^\s*([0-9a-f]{6,64}|[A-Za-z0-9_.-]+):\s+(.+?)\s*$"
)
_DOCKER_BYTE_PROGRESS_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*([KMGTP]?i?B)\s*/\s*(\d+(?:\.\d+)?)\s*([KMGTP]?i?B)",
    re.IGNORECASE,
)


class OperationConflictError(SecurityBoundaryError):
    """Raised when an operation conflicts with an active lock/operation on the same resource."""

    def __init__(
        self,
        code: str,
        message: str,
        status: int = int(HTTPStatus.CONFLICT),
        *,
        active_operation: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, status)
        self.active_operation = copy.deepcopy(active_operation) if active_operation else None


def format_progress_bytes(raw_bytes: int | float | None) -> str:
    if raw_bytes is None:
        return "0 B"
    val = float(max(0, raw_bytes))
    for unit, div in (("GiB", 1024.0 ** 3), ("MiB", 1024.0 ** 2), ("KiB", 1024.0)):
        if val >= div:
            return f"{val / div:.1f} {unit}"
    return f"{int(val)} B"


def _parse_docker_byte_pair(text: str) -> tuple[float, float] | None:
    m = _DOCKER_BYTE_PROGRESS_RE.search(text)
    if not m:
        return None
    try:
        cur_val = float(m.group(1))
        cur_unit = m.group(2).upper()
        tot_val = float(m.group(3))
        tot_unit = m.group(4).upper()
        cur_bytes = cur_val * _SIZE_UNIT_MULT.get(cur_unit, 1.0)
        tot_bytes = tot_val * _SIZE_UNIT_MULT.get(tot_unit, 1.0)
        if tot_bytes <= 0:
            return None
        return max(0.0, cur_bytes), max(0.0, tot_bytes)
    except (TypeError, ValueError):
        return None


class DockerPullProgressParser:
    """Parses `docker pull` layer output into honest step progress (with optional byte totals)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._layers: dict[str, dict[str, Any]] = {}
        self._pending: dict[str, str] = {}

    def _consume_line_locked(self, line: str) -> bool:
        cleaned = line.strip()
        if not cleaned:
            return False
        m = _DOCKER_LAYER_LINE_RE.match(cleaned)
        if not m:
            return False
        layer_id = m.group(1)
        msg = m.group(2).strip()
        low = msg.lower()
        if layer_id.lower() in ("digest", "status", "error"):
            return False

        entry = self._layers.get(layer_id) or {
            "phase": "waiting",
            "downloaded": False,
            "done": False,
            "currentBytes": 0.0,
            "totalBytes": 0.0,
            "hasBytes": False,
        }

        if low.startswith("downloading"):
            entry["phase"] = "downloading"
            pair = _parse_docker_byte_pair(msg)
            if pair is not None:
                cur_b, tot_b = pair
                entry["hasBytes"] = True
                entry["totalBytes"] = max(entry["totalBytes"], tot_b)
                entry["currentBytes"] = max(entry["currentBytes"], min(cur_b, entry["totalBytes"]))
        elif "verifying checksum" in low or "download complete" in low:
            entry["phase"] = "verifying"
            entry["downloaded"] = True
            if entry["hasBytes"]:
                entry["currentBytes"] = entry["totalBytes"]
        elif low.startswith("extracting"):
            entry["phase"] = "extracting"
            entry["downloaded"] = True
            pair = _parse_docker_byte_pair(msg)
            if pair is not None:
                cur_b, tot_b = pair
                entry["hasBytes"] = True
                entry["totalBytes"] = max(entry["totalBytes"], tot_b)
                entry["currentBytes"] = max(entry["currentBytes"], min(cur_b, entry["totalBytes"]))
        elif "pull complete" in low or "already exists" in low:
            entry["phase"] = "complete"
            entry["downloaded"] = True
            entry["done"] = True
            if entry["hasBytes"]:
                entry["currentBytes"] = entry["totalBytes"]
        elif "pulling fs layer" not in low and low != "waiting":
            return False

        self._layers[layer_id] = entry
        return True

    def feed_text(self, chunk: str, *, stream: str = "stdout") -> dict[str, Any] | None:
        if not chunk:
            return None
        with self._lock:
            combined = self._pending.get(stream, "") + chunk
            parts = re.split(r"[\r\n]+", combined)
            # Keep the trailing partial segment unless chunk ended cleanly on newline/CR
            if combined.endswith(("\n", "\r")):
                self._pending[stream] = ""
                complete_lines = parts
            else:
                self._pending[stream] = parts.pop() if parts else ""
                complete_lines = parts
            changed = False
            for line in complete_lines:
                if self._consume_line_locked(line):
                    changed = True
            return self._snapshot_locked() if changed else None

    def flush(self) -> dict[str, Any] | None:
        with self._lock:
            changed = False
            for rem in self._pending.values():
                if self._consume_line_locked(rem):
                    changed = True
            self._pending.clear()
            return self._snapshot_locked() if changed else None

    def _snapshot_locked(self) -> dict[str, Any]:
        total_layers = len(self._layers)
        if total_layers == 0:
            return {
                "progressMode": "indeterminate",
                "percent": None,
                "stage": "连接镜像仓库并解析清单",
                "detail": "正在等待镜像层清单…",
            }
        done_layers = sum(1 for item in self._layers.values() if item["done"])
        downloaded_layers = sum(1 for item in self._layers.values() if item["downloaded"])
        phases = [item["phase"] for item in self._layers.values()]
        if "extracting" in phases:
            stage = "下载并解压镜像层"
        elif "verifying" in phases:
            stage = "校验并解压镜像层"
        elif "downloading" in phases:
            stage = "下载镜像层"
        elif done_layers == total_layers:
            stage = "校验镜像摘要"
        else:
            stage = "拉取镜像层"

        byte_layers = [item for item in self._layers.values() if item["hasBytes"] and item["totalBytes"] > 0]
        if not byte_layers:
            # Non-TTY `docker pull` pipes omit byte progress; report honest layer completion counts.
            if done_layers == 0:
                return {
                    "progressMode": "indeterminate",
                    "percent": None,
                    "stage": stage,
                    "detail": (
                        f"已完成 0/{total_layers} 层（{downloaded_layers} 层已下载待解压）"
                        if downloaded_layers > 0
                        else f"已完成 0/{total_layers} 层（正在拉取镜像层）"
                    ),
                }
            pct = round(min(99.0, (done_layers / total_layers) * 99.0), 1)
            return {
                "progressMode": "determinate",
                "percent": pct,
                "stage": stage,
                "detail": f"已完成 {done_layers}/{total_layers} 层",
            }

        cur_obs = sum(float(item["currentBytes"]) for item in byte_layers)
        tot_obs = sum(float(item["totalBytes"]) for item in byte_layers)
        non_byte_layers = [item for item in self._layers.values() if not (item["hasBytes"] and item["totalBytes"] > 0)]
        mean_obs = tot_obs / len(byte_layers)
        weighted_cur = cur_obs + sum((mean_obs if item["done"] else 0.0) for item in non_byte_layers)
        weighted_tot = tot_obs + mean_obs * len(non_byte_layers)
        pct = round(max(0.0, min(99.0, (weighted_cur / weighted_tot) * 99.0)), 1) if weighted_tot > 0 else 0.0
        return {
            "progressMode": "determinate",
            "percent": pct,
            "stage": stage,
            "detail": f"已完成 {done_layers}/{total_layers} 层 · {format_progress_bytes(cur_obs)} / {format_progress_bytes(tot_obs)}",
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()


def run_streaming_command(
    argv: list[str],
    timeout_sec: float,
    *,
    env: Mapping[str, str] | None = None,
    on_output_chunk: Callable[[str, str], None] | None = None,
    max_stdout_bytes: int = 2 * 1024 * 1024,
    max_stderr_bytes: int = 256 * 1024,
    missing_bin_code: str = "DOCKER_BIN_MISSING",
    missing_bin_message: str = "未找到宿主机 Docker 客户端二进制或守护进程尚未就绪",
    timeout_code: str = "PULL_TIMEOUT",
    timeout_message: str = "容器引擎或远端镜像仓库响应超时，请检查网络连接后重试",
) -> tuple[int, str, str]:
    """Run a subprocess streaming stdout/stderr incrementally without shell=True."""
    try:
        proc = subprocess.Popen(
            argv,
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            start_new_session=(os.name == "posix"),
            env=dict(env) if env is not None else None,
            bufsize=0,
        )
    except OSError as exc:
        raise SecurityBoundaryError(
            missing_bin_code,
            missing_bin_message,
            int(HTTPStatus.SERVICE_UNAVAILABLE),
        ) from exc

    out_tail = bytearray()
    err_tail = bytearray()

    def _drain_pipe(pipe: Any, stream_name: str, tail_buf: bytearray, limit: int) -> None:
        if pipe is None:
            return
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            fd = pipe.fileno()
            while True:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                tail_buf.extend(chunk)
                if len(tail_buf) > limit:
                    del tail_buf[: len(tail_buf) - limit]
                if on_output_chunk is not None:
                    decoded = decoder.decode(chunk, final=False)
                    if decoded:
                        try:
                            on_output_chunk(stream_name, decoded)
                        except Exception:
                            pass
            rem = decoder.decode(b"", final=True)
            if rem and on_output_chunk is not None:
                try:
                    on_output_chunk(stream_name, rem)
                except Exception:
                    pass
        except OSError:
            pass
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    t_out = threading.Thread(
        target=_drain_pipe,
        args=(proc.stdout, "stdout", out_tail, max_stdout_bytes),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_drain_pipe,
        args=(proc.stderr, "stderr", err_tail, max_stderr_bytes),
        daemon=True,
    )
    t_out.start()
    t_err.start()

    try:
        rc = proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            proc.kill()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        raise SecurityBoundaryError(
            timeout_code,
            timeout_message,
            int(HTTPStatus.GATEWAY_TIMEOUT),
        ) from exc

    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    return (
        rc,
        bytes(out_tail).decode("utf-8", errors="replace"),
        bytes(err_tail).decode("utf-8", errors="replace"),
    )


def build_operation_public_view(
    op: dict[str, Any],
    *,
    include_result: bool = False,
) -> dict[str, Any]:
    status = str(op.get("status") or op.get("operationStatus") or "running")
    pct_raw = op.get("percent")
    pct_val: float | None = None
    if isinstance(pct_raw, (int, float)) and not isinstance(pct_raw, bool):
        pct_val = round(max(0.0, min(100.0, float(pct_raw))), 1)
    mode = str(op.get("progressMode") or ("determinate" if pct_val is not None else "indeterminate"))
    if mode not in ("determinate", "indeterminate"):
        mode = "indeterminate"
    if mode == "indeterminate":
        pct_val = None

    started_ms = int(op.get("startedAtMs") or op.get("createdAtMs") or 0)
    updated_ms = int(op.get("updatedAtMs") or started_ms)
    finished_ms = op.get("finishedAtMs")

    view: dict[str, Any] = {
        "operationId": str(op.get("operationId") or ""),
        "kind": str(op.get("kind") or ""),
        "target": str(op.get("target") or ""),
        "resourceKey": str(op.get("resourceKey") or op.get("target") or ""),
        "title": str(op.get("title") or op.get("target") or op.get("kind") or "后台任务"),
        "operationStatus": status,
        "stage": str(op.get("stage") or ""),
        "progressMode": mode,
        "percent": pct_val,
        "detail": str(op.get("detail") or ""),
        "startedAtMs": started_ms,
        "updatedAtMs": updated_ms,
        "finishedAtMs": int(finished_ms) if finished_ms is not None else None,
    }
    if op.get("suppressNotification") is True:
        view["suppressNotification"] = True
    if status == "succeeded" and include_result and op.get("result") is not None:
        view["result"] = copy.deepcopy(op["result"])
    elif status in ("failed", "interrupted"):
        view["errorCode"] = str(op.get("errorCode") or ("INTERRUPTED_BY_RESTART" if status == "interrupted" else "INTERNAL_ERROR"))
        view["error"] = str(op.get("errorMessage") or op.get("error") or ("服务已重启，操作在完成前中断" if status == "interrupted" else "后台执行失败"))
        if op.get("errorStatus") is not None:
            view["errorStatus"] = int(op["errorStatus"])
        details = op.get("errorDetails")
        if isinstance(details, dict):
            view.update(copy.deepcopy(details))
    return view


def save_operation_state_snapshot(
    state_file: Path,
    records: Iterable[dict[str, Any]],
    *,
    max_records: int = 32,
) -> None:
    """Persist operation snapshots ONLY at lifecycle boundaries (start/finish/reconcile)."""
    compact_list: list[dict[str, Any]] = []
    for rec in list(records)[-max(1, int(max_records)) :]:
        if not isinstance(rec, dict) or not rec.get("operationId"):
            continue
        item = build_operation_public_view(rec, include_result=False)
        compact_list.append(item)
    payload = {"version": 1, "operations": compact_list}
    encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    ensure_private_dir(state_file.parent, mode=0o700)
    atomic_write_private_bytes(state_file, encoded, mode=0o600)


def reconcile_interrupted_operations(
    state_file: Path,
    *,
    wall_clock: Callable[[], float] = time.time,
    max_records: int = 32,
    interrupted_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Load persisted operations on startup and mark leftover running/queued items as interrupted."""
    try:
        loaded = read_private_json(state_file)
    except SecurityBoundaryError as exc:
        if exc.code != "CORRUPTED_STATE_JSON":
            raise
        # These snapshots are display history, not the authoritative plugin state.
        logging.getLogger(__name__).warning("Operation history is malformed; starting without old history")
        return []
    if not isinstance(loaded, dict):
        return []
    raw_ops = loaded.get("operations")
    if not isinstance(raw_ops, list):
        return []

    now_ms = int(wall_clock() * 1000)
    reconciled: list[dict[str, Any]] = []
    dirty = False

    for entry in raw_ops[-max(1, int(max_records)) :]:
        if not isinstance(entry, dict) or not isinstance(entry.get("operationId"), str):
            dirty = True
            continue
        status = str(entry.get("operationStatus") or entry.get("status") or "")
        normalized = build_operation_public_view(entry, include_result=False)
        if status in ACTIVE_OP_STATUSES:
            dirty = True
            if interrupted_ids is not None:
                interrupted_ids.append(str(entry.get("operationId")))
            normalized["operationStatus"] = "interrupted"
            normalized["stage"] = "服务重启中断"
            normalized["progressMode"] = "indeterminate"
            normalized["percent"] = None
            normalized["detail"] = "服务重启时原后台任务尚未结束，已标记为中断，请刷新确认当前状态。"
            normalized["updatedAtMs"] = now_ms
            normalized["finishedAtMs"] = now_ms
            normalized["errorCode"] = "INTERRUPTED_BY_RESTART"
            normalized["error"] = "服务重启导致操作中断，请核对当前状态后按需重试。"
        reconciled.append(normalized)

    if dirty:
        save_operation_state_snapshot(state_file, reconciled, max_records=max_records)
    return reconciled


class HubOperationCoordinator:
    """Resource-scoped operation tracker & lock coordinator for Hub market mutations."""

    def __init__(
        self,
        state_file: Path | None = None,
        *,
        wall_clock: Callable[[], float] = time.time,
        max_retained: int = 32,
        logger: logging.Logger | None = None,
        on_change: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._state_file = state_file
        self._wall_clock = wall_clock
        self._max_retained = max(4, int(max_retained))
        self._on_change = on_change
        self._logger = (
            logger
            if logger is not None
            else (log_utils.get_service_logger("hub") if log_utils is not None and state_file is not None else None)
        )
        self._lock = threading.Lock()
        self._held_scopes: dict[str, str] = {}
        self._operations: dict[str, dict[str, Any]] = {}
        self._op_order: list[str] = []
        self._op_events: dict[str, threading.Event] = {}
        if self._state_file is not None:
            interrupted_ids: list[str] = []
            for item in reconcile_interrupted_operations(
                self._state_file,
                wall_clock=self._wall_clock,
                max_records=self._max_retained,
                interrupted_ids=interrupted_ids,
            ):
                oid = item["operationId"]
                rec = {
                    **item,
                    "status": item["operationStatus"],
                    "errorMessage": item.get("error"),
                }
                self._operations[oid] = rec
                self._op_order.append(oid)
            if interrupted_ids and log_utils is not None:
                log_utils.log_event(
                    self._logger,
                    logging.WARNING,
                    "operation_interrupted_on_boot",
                    count=len(interrupted_ids),
                    latest_op=interrupted_ids[-1],
                )

    def _persist_locked(self) -> None:
        if self._state_file is None:
            return
        try:
            save_operation_state_snapshot(
                self._state_file,
                [self._operations[oid] for oid in self._op_order if oid in self._operations],
                max_records=self._max_retained,
            )
        except (OSError, SecurityBoundaryError):
            # Retain the in-memory operation and its normal lifecycle even if a
            # display-history snapshot cannot safely be written.
            logging.getLogger(__name__).warning("Could not persist operation history")

    def _prune_locked(self) -> None:
        finished = [
            oid
            for oid in self._op_order
            if oid in self._operations and self._operations[oid]["status"] not in ACTIVE_OP_STATUSES
        ]
        while len(finished) > self._max_retained:
            drop_id = finished.pop(0)
            self._operations.pop(drop_id, None)
            self._op_events.pop(drop_id, None)
            self._op_order = [oid for oid in self._op_order if oid != drop_id]

    def list_operations(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                build_operation_public_view(self._operations[oid], include_result=False)
                for oid in reversed(self._op_order)
                if oid in self._operations
            ]

    def get_operation(self, operation_id: str) -> dict[str, Any] | None:
        with self._lock:
            op = self._operations.get((operation_id or "").strip())
            if op is None:
                return None
            return {"ok": True, **build_operation_public_view(op, include_result=True)}

    def _notify_change(self, op_snapshot: dict[str, Any] | None) -> None:
        cb = self._on_change
        if cb is None or op_snapshot is None:
            return
        try:
            cb(op_snapshot)
        except Exception:
            pass

    def update_progress(
        self,
        operation_id: str,
        *,
        stage: str | None = None,
        progress_mode: str | None = None,
        percent: float | None = None,
        detail: str | None = None,
    ) -> None:
        """Update in-memory operation progress without touching disk flash."""
        now_ms = int(self._wall_clock() * 1000)
        snapshot: dict[str, Any] | None = None
        with self._lock:
            op = self._operations.get(operation_id)
            if op is None or op["status"] not in ACTIVE_OP_STATUSES:
                return
            if stage is not None:
                op["stage"] = stage
            if progress_mode is not None:
                op["progressMode"] = progress_mode
            if progress_mode == "indeterminate":
                op["percent"] = None
            elif percent is not None:
                op["percent"] = round(max(0.0, min(100.0, float(percent))), 1)
            if detail is not None:
                op["detail"] = detail
            op["updatedAtMs"] = now_ms
            snapshot = build_operation_public_view(op, include_result=False)
        self._notify_change(snapshot)

    def run_operation(
        self,
        *,
        kind: str,
        target: str,
        resource_key: str,
        lock_scopes: Iterable[str],
        title: str,
        initial_stage: str,
        runner_fn: Callable[[str], dict[str, Any]],
        wait_timeout_sec: float | None = None,
        error_mapper: Callable[[BaseException], tuple[int, str, str]] | None = None,
        suppress_notification: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        scopes = sorted({s.strip() for s in lock_scopes if s and s.strip()})
        now_ms = int(self._wall_clock() * 1000)
        op_id = f"hub-op-{secrets.token_hex(6)}"
        done_ev = threading.Event()

        with self._lock:
            for scope in scopes:
                holder_id = self._held_scopes.get(scope)
                if holder_id is not None:
                    holder = self._operations.get(holder_id)
                    active_view = (
                        build_operation_public_view(holder, include_result=False)
                        if holder is not None
                        else None
                    )
                    raise OperationConflictError(
                        "OPERATION_IN_PROGRESS",
                        "存在冲突的插件操作正在进行，请等待当前任务完成",
                        int(HTTPStatus.CONFLICT),
                        active_operation=active_view,
                    )

            for scope in scopes:
                self._held_scopes[scope] = op_id

            self._operations[op_id] = {
                "operationId": op_id,
                "kind": kind,
                "target": target,
                "resourceKey": resource_key,
                "title": title,
                "status": "running",
                "stage": initial_stage,
                "progressMode": "indeterminate",
                "percent": None,
                "detail": initial_stage,
                "startedAtMs": now_ms,
                "updatedAtMs": now_ms,
                "finishedAtMs": None,
                "result": None,
                "errorStatus": None,
                "errorCode": None,
                "errorMessage": None,
                **({"suppressNotification": True} if suppress_notification else {}),
            }
            self._op_order.append(op_id)
            self._op_events[op_id] = done_ev
            self._prune_locked()
            self._persist_locked()
            created_snapshot = build_operation_public_view(self._operations[op_id], include_result=False)
        self._notify_change(created_snapshot)

        result_box: list[dict[str, Any]] = []
        exc_box: list[BaseException] = []

        def _execute() -> None:
            try:
                res = runner_fn(op_id)
                finish_ms = int(self._wall_clock() * 1000)
                enriched = dict(res)
                enriched.setdefault("operationId", op_id)
                enriched.setdefault("operationStatus", "succeeded")
                result_box.append(enriched)
                done_snapshot: dict[str, Any] | None = None
                with self._lock:
                    op = self._operations.get(op_id)
                    if op is not None:
                        op["status"] = "succeeded"
                        op["stage"] = "已完成"
                        op["detail"] = op.get("detail") or "已完成"
                        if op.get("progressMode") == "determinate":
                            op["percent"] = 100.0
                        op["updatedAtMs"] = finish_ms
                        op["finishedAtMs"] = finish_ms
                        op["result"] = copy.deepcopy(enriched)
                        done_snapshot = build_operation_public_view(op, include_result=False)
                    for scope in scopes:
                        if self._held_scopes.get(scope) == op_id:
                            self._held_scopes.pop(scope, None)
                    self._persist_locked()
                self._notify_change(done_snapshot)
            except BaseException as exc:
                finish_ms = int(self._wall_clock() * 1000)
                exc_box.append(exc)
                if error_mapper is not None:
                    try:
                        err_status, err_code, err_msg = error_mapper(exc)
                        err_status = int(err_status) if err_status is not None else None
                    except Exception:
                        err_status, err_code, err_msg = 500, "PLUGIN_OPERATION_FAILED", "插件操作未完成"
                    if log_utils is not None and self._logger is not None:
                        log_utils.log_event(
                            self._logger,
                            logging.ERROR,
                            "operation_failed",
                            op_id=op_id,
                            kind=kind,
                            target=target,
                            error_code=err_code,
                            exc_type=type(exc).__name__,
                            error=str(exc),
                        )
                    else:
                        print(
                            f"[hub-op:{op_id}] kind={kind} target={target} failed ({err_code}): {type(exc).__name__}: {exc}",
                            file=sys.stderr,
                        )
                else:
                    raw_status = getattr(exc, "status_code", None)
                    if raw_status is None:
                        raw_status = getattr(exc, "status", None)
                    err_status = int(raw_status) if raw_status is not None else None
                    err_code = str(getattr(exc, "code", None) or "PLUGIN_OPERATION_FAILED")
                    err_msg = str(exc) or "插件操作未完成"
                fail_snapshot: dict[str, Any] | None = None
                with self._lock:
                    op = self._operations.get(op_id)
                    if op is not None:
                        op["status"] = "failed"
                        op["stage"] = "执行失败"
                        op["progressMode"] = "indeterminate"
                        op["percent"] = None
                        op["updatedAtMs"] = finish_ms
                        op["finishedAtMs"] = finish_ms
                        op["errorStatus"] = int(err_status) if err_status is not None else None
                        op["errorCode"] = err_code
                        op["errorMessage"] = err_msg
                        fail_snapshot = build_operation_public_view(op, include_result=False)
                    for scope in scopes:
                        if self._held_scopes.get(scope) == op_id:
                            self._held_scopes.pop(scope, None)
                    self._persist_locked()
                self._notify_change(fail_snapshot)
            finally:
                done_ev.set()

        if wait_timeout_sec is None:
            _execute()
            if exc_box:
                raise exc_box[0]
            return int(HTTPStatus.OK), result_box[0]

        worker = threading.Thread(target=_execute, name=f"hub-op-{op_id[-6:]}", daemon=True)
        try:
            worker.start()
        except Exception as exc:
            spawn_fail_snapshot: dict[str, Any] | None = None
            with self._lock:
                for scope in scopes:
                    if self._held_scopes.get(scope) == op_id:
                        self._held_scopes.pop(scope, None)
                op = self._operations.get(op_id)
                if op is not None:
                    finish_ms = int(self._wall_clock() * 1000)
                    op["status"] = "failed"
                    op["stage"] = "启动失败"
                    op["updatedAtMs"] = finish_ms
                    op["finishedAtMs"] = finish_ms
                    op["errorCode"] = "THREAD_SPAWN_FAILED"
                    op["errorMessage"] = "无法启动后台操作线程"
                    spawn_fail_snapshot = build_operation_public_view(op, include_result=False)
                self._persist_locked()
            self._notify_change(spawn_fail_snapshot)
            done_ev.set()
            raise exc
        if done_ev.wait(timeout=max(0.0, float(wait_timeout_sec))):
            worker.join(timeout=1.0)
            if exc_box:
                raise exc_box[0]
            return int(HTTPStatus.OK), result_box[0]

        with self._lock:
            op = self._operations.get(op_id)
            accepted_view = (
                build_operation_public_view(op, include_result=False)
                if op is not None
                else {"operationId": op_id, "operationStatus": "running"}
            )
        return int(HTTPStatus.ACCEPTED), {"ok": True, "accepted": True, **accepted_view}
