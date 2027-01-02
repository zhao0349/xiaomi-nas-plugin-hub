"""Bounded paged diagnostics and two representations of one exported snapshot."""
from __future__ import annotations

import base64
import heapq
import inspect
import json
import os
import stat
import struct
import subprocess
import tempfile
import threading
import time
import zipfile
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO
from collections.abc import Callable, Iterable, Iterator
from urllib.parse import parse_qs, urlencode

from . import diagnostics as legacy
from shared.plugin_runtime.log_utils import HUB_CORE_LOG_FILENAMES, log_event
import logging
from .manifest import PLUGIN_ID_RE, resolve_manifest_diagnostics, resolve_manifest_logging

RAW_LIMIT = 64 * 1024 * 1024
MESSAGE_LIMIT = 64 * 1024
PREVIEW_LIMIT = 256 * 1024
PAGE_ROWS = 200
# Sorting runs contain only cleaned text; the separate limit bounds JSON overhead
# from very short source lines and leaves room for the archive.
SPOOL_LIMIT = 256 * 1024 * 1024
PERSISTENT_SCAN_LIMIT = 256 * 1024 * 1024
RUN_BYTES = 2 * 1024 * 1024
RAW_LINE_LIMIT = 1024 * 1024
CHUNK_BYTES = 64 * 1024
JOURNAL_TIMEOUT = 10.0
CAPTURE_TIMEOUT = 55.0
PREVIEW_TIMEOUT = 12.0
LEVELS = ("critical", "error", "warning", "info", "debug", "unknown")
PRIORITY = {"0": "critical", "1": "critical", "2": "critical", "3": "error",
            "4": "warning", "5": "info", "6": "info", "7": "debug"}
LEVEL_PRIORITY_RANGE = {
    "critical": "0..2",
    "error": "3..3",
    "warning": "4..4",
    "info": "5..6",
    "debug": "7..7",
}
CORE_TARGETS = {
    "hub": "xiaomi-plugin-hub.service",
    "hub-restore": "xiaomi-plugin-hub-restore.service",
    "boot-restore": legacy.BOOT_RESTORE_SYSLOG_TARGET,
    "hub-update": "xiaomi-plugin-hub-update.service",
}
_CAPTURE_LOCK = threading.Lock()


class DiagnosticsError(ValueError):
    def __init__(self, message: str, status: int = 400, code: str = "INVALID_REQUEST"):
        super().__init__(message)
        self.status, self.code = status, code


def _oversize() -> DiagnosticsError:
    return DiagnosticsError("日志超过单次诊断上限，请缩短时间范围或分批选择插件后重试。",
                            413, "DIAGNOSTICS_TOO_LARGE")


def _timestamp(value: str) -> datetime:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError) as exc:
        raise DiagnosticsError("时间筛选须为 UTC（YYYY-MM-DDTHH:mm:ssZ）") from exc


def parse_options(values: dict[str, Any], *, query: bool = False, preview: bool = False) -> dict[str, Any]:
    allowed = {"scope", "pluginIds", "windowMinutes"} | (
        {"page", "cursor", "level", "keyword", "source", "from", "to"} if preview else set()
    )
    if set(values) - allowed:
        raise DiagnosticsError("不支持的诊断范围或筛选参数")
    scope = values.get("scope")
    if scope not in ("overview", "all", "plugins"):
        raise DiagnosticsError("请选择有效的诊断范围")
    ids = values.get("pluginIds", "" if query else [])
    if query and isinstance(ids, str):
        ids = ids.split(",") if ids else []
    if not isinstance(ids, list) or any(not isinstance(pid, str) or not PLUGIN_ID_RE.fullmatch(pid) for pid in ids):
        raise DiagnosticsError("插件 ID 无效")
    if len(ids) != len(set(ids)) or (scope == "plugins") != bool(ids):
        raise DiagnosticsError("插件范围不能为空、重复或用于其他范围")

    def integer(key: str, default: int) -> int:
        raw = values.get(key, default)
        if query and isinstance(raw, str) and raw.isascii() and raw.isdigit() and len(raw) <= 9:
            raw = int(raw)
        if type(raw) is not int:
            raise DiagnosticsError(f"{key} 参数无效")
        return raw

    window = integer("windowMinutes", legacy.DEFAULT_LOG_WINDOW_MINUTES)
    if window != 0 and not (5 <= window <= 1440):
        raise DiagnosticsError("日志回溯窗口须为 5~1440 分钟；0 表示当前仍保留的全部日志")
    options: dict[str, Any] = dict(scope=scope, plugin_ids=ids, window_minutes=window)
    if preview:
        page = integer("page", 1)
        if page < 1:
            raise DiagnosticsError("页码无效")
        level = values.get("level", "all")
        if level not in ("all", *LEVELS):
            raise DiagnosticsError("日志级别无效")
        filters = {}
        for key in ("keyword", "source", "from", "to"):
            item = values.get(key, "")
            if not isinstance(item, str) or len(item) > 200:
                raise DiagnosticsError(f"{key} 筛选无效")
            if key in ("from", "to") and item:
                item = _timestamp(item).strftime("%Y-%m-%dT%H:%M:%SZ")
            filters[key] = item
        if filters["from"] and filters["to"] and filters["from"] > filters["to"]:
            raise DiagnosticsError("查看起始时间不得晚于结束时间")
        cursor = values.get("cursor", "")
        try:
            if not isinstance(cursor, str) or len(cursor) > 256:
                raise ValueError
            boundary = tuple(json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))) if cursor else None
            if boundary is not None and (len(boundary) != 3 or not isinstance(boundary[0], str)
                                         or not isinstance(boundary[1], str) or type(boundary[2]) is not int):
                raise ValueError
        except (ValueError, TypeError, UnicodeDecodeError) as exc:
            raise DiagnosticsError("分页游标无效，请重新生成预览") from exc
        options.update(page=page, level=level, cursor=boundary, **filters)
    return options


def query_options(raw: str, *, preview: bool = False) -> dict[str, Any]:
    items = parse_qs(raw, keep_blank_values=True)
    if any(len(values) != 1 for values in items.values()):
        raise DiagnosticsError("诊断参数不能重复")
    return parse_options({key: val[0] for key, val in items.items()}, query=True, preview=preview)


def download_query(options: dict[str, Any]) -> str:
    params = {"scope": options["scope"], "windowMinutes": options["window_minutes"]}
    if options["plugin_ids"]:
        params["pluginIds"] = ",".join(options["plugin_ids"])
    return urlencode(params)


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class RawBudget:
    def __init__(self, limit: int):
        self.limit = limit
        self.used = 0

    def consume(self, data: bytes | int) -> None:
        self.used += data if isinstance(data, int) else len(data)
        if self.used > self.limit:
            raise _oversize()


class _PersistentScanLimit(Exception):
    """The separate scan budget ended; already selected records remain valid."""


def _lines(chunks: Iterable[bytes], budget: RawBudget, *,
           limit_scan: bool = False) -> Iterator[tuple[bytes, bool, int]]:
    """Count raw bytes including delimiters and discarded/oversized records."""
    buf = bytearray()
    overflow = False
    raw_size = 0
    for chunk in chunks:
        scan_exceeded = limit_scan and len(chunk) > budget.limit - budget.used
        if scan_exceeded:
            # Preserve completed lines inside the last allowed chunk, but
            # never present a fragment cut by the scanning limit as a record.
            chunk = chunk[:max(0, budget.limit - budget.used)]
        budget.consume(chunk)
        parts = chunk.split(b"\n")
        for i, part in enumerate(parts):
            raw_size += len(part)
            remaining = RAW_LINE_LIMIT - len(buf)
            if len(part) > remaining:
                overflow = True
            buf.extend(part[:remaining])
            if i < len(parts) - 1:
                yield bytes(buf), overflow, raw_size + 1
                buf.clear()
                overflow = False
                raw_size = 0
        if scan_exceeded:
            raise _PersistentScanLimit
    if buf or overflow:
        yield bytes(buf), overflow, raw_size


def _journal_chunks(target: str, window: int, captured: int, deadline: float, *,
                    since: int | None = None, until: int | None = None,
                    priority: str | None = None, max_entries: int | None = None,
                    extra_allowed_units: set[str] | frozenset[str] = frozenset()) -> Iterator[bytes]:
    if not legacy._is_allowed_log_target(target, extra_allowed_units=extra_allowed_units):
        raise DiagnosticsError("不受支持的日志来源")
    until_epoch = captured + 1 if until is None else until
    args = ["journalctl", "--no-pager", "--quiet", "--output=json", "--all",
            "--output-fields=MESSAGE,PRIORITY,__REALTIME_TIMESTAMP", f"--until=@{until_epoch}"]
    if target == legacy.BOOT_RESTORE_SYSLOG_TARGET:
        args.append(f"--identifier={legacy.BOOT_RESTORE_SYSLOG_TAG}")
    else:
        args.append(f"--unit={target}")
    if since is not None or window:
        args.append(f"--since=@{since if since is not None else captured - window * 60}")
    if priority:
        args.extend(["-p", priority])
    if max_entries is not None:
        args.extend(["-n", str(max_entries)])
    end = min(deadline, time.monotonic() + JOURNAL_TIMEOUT)
    yield from legacy._journal_output_chunks(args, end)


def _invoke_journal_chunks(journal_chunks: Callable[..., Iterable[bytes]], unit: str, window: int,
                           capture: int, deadline: float, *,
                           since: int | None = None, until: int | None = None,
                           priority: str | None = None) -> Iterable[bytes]:
    kwargs: dict[str, Any] = {}
    if since is not None:
        kwargs["since"] = since
    if until is not None:
        kwargs["until"] = until
    if priority is not None:
        kwargs["priority"] = priority
    if kwargs:
        try:
            params = inspect.signature(journal_chunks).parameters
        except (TypeError, ValueError):
            params = {}
        accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        if not accepts_var_kw:
            kwargs = {
                k: v for k, v in kwargs.items()
                if k in params and params[k].kind in (
                    inspect.Parameter.KEYWORD_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                )
            }
    return journal_chunks(unit, window, capture, deadline, **kwargs)


def record_initial_install_failure(
    logger,
    plugin_id: str,
    unit: str,
    started_at: int,
    *,
    manifest: dict[str, Any] | None = None,
) -> None:
    """Best effort: preserve a few sanitized lines before first-install rollback."""
    expected_unit = resolve_manifest_diagnostics(manifest, plugin_id=plugin_id)["unit"]
    if unit != expected_unit:
        return
    try:
        with closing(_journal_chunks(unit, 0, int(time.time()), time.monotonic() + 2,
                                     since=started_at, max_entries=12,
                                     extra_allowed_units={expected_unit})) as chunks:
            for raw, overflow, _raw_size in _lines(chunks, RawBudget(256 * 1024)):
                if overflow:
                    continue
                try:
                    row = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(row, dict):
                    continue
                message, _ = legacy.sanitize_log_message(row.get("MESSAGE"), max_chars=160)
                if message:
                    priority = row.get("PRIORITY")
                    log_event(logger, logging.WARNING, "plugin_initial_start_journal", plugin=plugin_id,
                              source_priority=priority if isinstance(priority, str) and priority in PRIORITY else None,
                              message=message, persist=True)
    except Exception as exc:
        log_event(logger, logging.WARNING, "plugin_initial_start_journal_unavailable",
                  plugin=plugin_id, reason=type(exc).__name__, persist=True)


def _file_chunks(path: Path) -> Iterator[bytes]:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular log file")
        # Freeze the original file length, even if a running logger keeps appending.
        remaining = st.st_size
        while remaining:
            data = os.read(fd, min(remaining, CHUNK_BYTES))
            if not data:
                break
            remaining -= len(data)
            yield data
    finally:
        os.close(fd)


def _journal_timestamp(value: Any) -> str:
    try:
        secs, micros = divmod(int(value), 1_000_000)
        return datetime.fromtimestamp(secs, timezone.utc).replace(microsecond=micros).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _sort_timestamp(value: str, *, end: bool = False) -> str:
    # Preserve actual precision in exported records, but normalize the comparison key.
    if len(value) == 20 and value.endswith("Z"):
        return value[:-1] + (".999999Z" if end else ".000000Z")
    return value


def _record(source: str, timestamp: str, priority: str, raw: Any, overflow: bool = False, *, origin: str = "journal") -> dict | None:
    if overflow:
        message = "单条原始日志超长，内容无法安全解析"
    else:
        message, _ = legacy.sanitize_log_message(raw, max_chars=None)
        if message is None:
            return None
    payload = message.encode("utf-8", errors="replace")
    clipped = overflow or len(payload) > MESSAGE_LIMIT
    if len(payload) > MESSAGE_LIMIT:
        message = payload[:MESSAGE_LIMIT - 3].decode("utf-8", errors="ignore") + "…"
    return {"timestamp": timestamp, "source": source, "origin": origin, "priority": priority,
            "level": PRIORITY.get(priority, "unknown"), "message": message, "truncated": clipped}


_RUN_HEADER = struct.Struct("!IIQI")


class SortedRuns:
    """External merge of small sorted runs; no whole-window Python list."""
    def __init__(self, path: Path):
        self.path = path
        self.runs: list[BinaryIO] = []
        self.buffer: list[tuple[str, str, int, bytes]] = []
        self.sequence: dict[str, int] = {}
        self.buffer_bytes = self.total = self.count = 0

    def add(self, record: dict) -> None:
        line = _json_bytes(record)
        source = record["source"]
        seq = self.sequence.get(source, 0)
        self.sequence[source] = seq + 1
        self.buffer.append((_sort_timestamp(record["timestamp"]), source, seq, line))
        self.total += len(line) + 24
        if self.total > SPOOL_LIMIT:
            raise _oversize()
        self.buffer_bytes += len(line) + 24
        self.count += 1
        if self.buffer_bytes >= RUN_BYTES:
            self.flush()

    def flush(self) -> None:
        if not self.buffer:
            return
        self.buffer.sort()
        out = tempfile.TemporaryFile("w+b", dir=self.path)
        self.runs.append(out)
        pack = _RUN_HEADER.pack
        write = out.write
        for sort_ts, source, seq, line in self.buffer:
            ts_b = sort_ts.encode("utf-8")
            src_b = source.encode("utf-8")
            write(pack(len(ts_b), len(src_b), seq, len(line)))
            write(ts_b)
            write(src_b)
            write(line)
        out.flush()
        self.buffer.clear()
        self.buffer_bytes = 0

    @staticmethod
    def _run(reader: BinaryIO) -> Iterator[tuple[str, str, int, bytes]]:
        reader.seek(0)
        unpack = _RUN_HEADER.unpack
        header_size = _RUN_HEADER.size
        read = reader.read
        while header := read(header_size):
            ts_len, src_len, seq, line_len = unpack(header)
            payload = read(ts_len + src_len + line_len)
            src_end = ts_len + src_len
            yield (
                payload[:ts_len].decode("utf-8"),
                payload[ts_len:src_end].decode("utf-8"),
                seq,
                payload[src_end:],
            )

    def close(self) -> None:
        for run in self.runs:
            run.close()
        self.runs.clear()
        self.buffer.clear()
        self.buffer_bytes = 0

    def entries(self) -> Iterator[bytes]:
        if not self.runs:
            yield from (item[3] for item in sorted(self.buffer))
            return
        self.flush()
        yield from (item[3] for item in heapq.merge(*(self._run(p) for p in self.runs)))


def _source_meta(report: dict, selected: dict[str, tuple[dict, dict]], scope: str) -> tuple[dict[str, str], dict[str, str]]:
    targets = dict(CORE_TARGETS) if scope == "all" else {}
    persistent: dict[str, str] = dict(HUB_CORE_LOG_FILENAMES) if scope == "all" else {}
    for pid, (st_obj, manifest) in selected.items():
        sig_status = st_obj.get("signatureStatus") if isinstance(st_obj, dict) else None
        diag_cfg = resolve_manifest_diagnostics(manifest, plugin_id=pid, signature_status=sig_status)
        log_cfg = resolve_manifest_logging(manifest, plugin_id=pid, signature_status=sig_status)
        unit = manifest["service"]
        if unit == diag_cfg["unit"] and pid not in CORE_TARGETS:
            targets[pid] = unit
            if diag_cfg["persistentLog"] and log_cfg["persistent"] and log_cfg["filename"]:
                persistent[pid] = log_cfg["filename"]
        else:
            report["logs"]["omittedUnits"].append({"unit": unit, "reason": "unsupported_service_unit"})
    return targets, persistent


def _matches_metadata(source: str, timestamp: str, priority: str, filters: dict) -> bool:
    level = PRIORITY.get(priority, "unknown")
    return ((filters["level"] == "all" or level == filters["level"])
            and (not filters["source"] or source == filters["source"])
            and (not filters["from"] or _sort_timestamp(timestamp) >= _sort_timestamp(filters["from"]))
            and (not filters["to"] or bool(timestamp) and _sort_timestamp(timestamp) <= _sort_timestamp(filters["to"], end=True)))


def _log_snapshot(report: dict, root: Path, targets: dict[str, str], persistent: dict[str, str],
                  capture: int, budget: RawBudget, spool: SortedRuns, execute: bool,
                  journal_chunks: Callable[..., Iterable[bytes]], capture_timeout: float, *,
                  preview_filters: dict | None = None) -> None:
    logs = report["logs"]
    window = report["options"]["windowMinutes"]
    window_since = capture - window * 60 if window else None
    stop = datetime.fromtimestamp(capture + 1, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    deadline = time.monotonic() + capture_timeout
    logs["sources"] = [{"id": source, "label": source} for source in sorted(set(targets) | set(persistent))]

    active_targets = targets
    active_persistent = persistent
    effective_since = window_since
    effective_end_epoch = capture + 1
    effective_end = stop
    journal_since: int | None = None
    journal_until: int | None = None
    journal_priority: str | None = None

    if preview_filters is not None:
        source_filter = preview_filters.get("source", "")
        if source_filter:
            active_targets = {source_filter: targets[source_filter]} if source_filter in targets else {}
            active_persistent = {source_filter: persistent[source_filter]} if source_filter in persistent else {}
        filter_from = preview_filters.get("from", "")
        filter_to = preview_filters.get("to", "")
        from_epoch = int(_timestamp(filter_from).timestamp()) if filter_from else None
        to_epoch = int(_timestamp(filter_to).timestamp()) if filter_to else None
        if from_epoch is not None:
            effective_since = max(window_since, from_epoch) if window_since is not None else from_epoch
            journal_since = effective_since
        if to_epoch is not None:
            effective_end_epoch = min(capture + 1, to_epoch)
            effective_end = min(stop, filter_to)
            journal_until = min(capture + 1, to_epoch + 1)
        journal_priority = LEVEL_PRIORITY_RANGE.get(preview_filters.get("level", "all"))

    effective_start = (datetime.fromtimestamp(effective_since, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                       if effective_since is not None else "")
    empty_range = effective_since is not None and effective_since > effective_end_epoch

    def add(record):
        if record is None:
            logs["droppedUnsafeCount"] += 1
        else:
            logs["truncatedRecordCount"] += int(record["truncated"])
            spool.add(record)

    if not execute:
        report["sectionStatus"]["logs"] = "skipped_offline"
    elif not empty_range:
        for source, unit in active_targets.items():
            if time.monotonic() >= deadline:
                logs["omittedUnits"].append({"unit": unit, "reason": "total_deadline_exceeded"})
                continue
            logs["unitsQueried"].append(unit)
            try:
                chunks = iter(_invoke_journal_chunks(
                    journal_chunks, unit, window, capture, deadline,
                    since=journal_since, until=journal_until, priority=journal_priority,
                ))
                try:
                    for raw, overflow, _raw_size in _lines(chunks, budget):
                        if overflow:
                            if preview_filters is not None and not _matches_metadata(source, "", "", preview_filters):
                                continue
                            add(_record(source, "", "", None, True))
                            continue
                        try:
                            obj = json.loads(raw)
                        except (ValueError, UnicodeDecodeError):
                            add(None)
                            continue
                        if not isinstance(obj, dict):
                            add(None)
                            continue
                        raw_priority = obj.get("PRIORITY")
                        priority = raw_priority if isinstance(raw_priority, str) and raw_priority in PRIORITY else ""
                        timestamp = _journal_timestamp(obj.get("__REALTIME_TIMESTAMP"))
                        if preview_filters is not None and not _matches_metadata(source, timestamp, priority, preview_filters):
                            continue
                        add(_record(source, timestamp, priority, obj.get("MESSAGE")))
                finally:
                    close = getattr(chunks, "close", None)
                    if close:
                        close()
            except (OSError, subprocess.SubprocessError) as exc:
                logs["omittedUnits"].append({"unit": unit, "reason": type(exc).__name__})

    scan_budget = RawBudget(PERSISTENT_SCAN_LIMIT)
    logs_dir = root / "data/plugin/plugin-hub/logs"
    if not empty_range and active_persistent and legacy._has_non_symlink_ancestors(logs_dir, root):
        for source in sorted(active_persistent):
            base = active_persistent[source]
            for name in (base + ".1", base):
                path = logs_dir / name
                if not path.exists() and not path.is_symlink():
                    continue
                if scan_budget.used >= scan_budget.limit:
                    logs["persistentOmittedFiles"].append({"file": name, "reason": "scan_limit"})
                    continue
                try:
                    chunks = _file_chunks(path)
                    try:
                        for raw, overflow, raw_size in _lines(chunks, scan_budget, limit_scan=True):
                            line = raw.decode("utf-8", errors="replace")
                            match = legacy._PERSISTENT_LINE_RE.match(line)
                            if match:
                                timestamp, level, _, body = match.groups()
                                if (effective_start and timestamp < effective_start) or timestamp > effective_end:
                                    continue
                                priority = legacy._LEVEL_TO_PRIORITY.get(level, "")
                            else:
                                timestamp, priority, body = "", "", line
                                if window:
                                    logs["unknownTimestampCount"] += 1
                                    continue
                            if preview_filters is not None and not _matches_metadata(source, timestamp, priority, preview_filters):
                                continue
                            budget.consume(raw_size)
                            add(_record(source, timestamp, priority, body, overflow, origin=name))
                    finally:
                        chunks.close()
                    logs["persistentFilesRead"].append(name)
                except _PersistentScanLimit:
                    logs["persistentOmittedFiles"].append({"file": name, "reason": "scan_limit"})
                except OSError as exc:
                    logs["persistentOmittedFiles"].append({"file": name, "reason": type(exc).__name__})
    elif not empty_range and active_persistent:
        logs["persistentOmittedFiles"].append({"file": "logs", "reason": "unsafe_symlink"})
    logs["rawBytes"] = budget.used
    logs["scannedPersistentBytes"] = scan_budget.used
    if logs["omittedUnits"] or logs["persistentOmittedFiles"] or logs["unknownTimestampCount"]:
        report["sectionStatus"]["logs"] = "degraded"
    if logs["truncatedRecordCount"]:
        report["truncated"] = True
        report["truncationReasons"].append("record_size_limit")


@contextmanager
def _capture_diagnostics(*, installer=None, root: Path = Path("/"), user_id: str = "u10001",
                        execute_system: bool = False, scope: str, plugin_ids: list[str],
                        window_minutes: int, journal_chunks=None, preview_filters: dict | None = None,
                        export_parent: Path | None = None, export_boundary: Path | None = None):
    if installer is not None:
        root, user_id, execute_system = installer.root, installer.user_id, installer.execute_system
    raw_root = root
    root = root.resolve()
    uid = user_id if user_id.startswith("u") else f"u{user_id}"
    eff_execute = bool(execute_system) and not raw_root.is_symlink() and root == Path("/").resolve()
    if scope == "plugins":
        # Resolve each selector to its owned, validated state before any collection.
        selected = {}
        for pid in plugin_ids:
            state = legacy._read_states_readonly(root, uid, pid).get(pid)
            if state is None:
                raise DiagnosticsError("插件未安装或不属于当前用户", 404, "PLUGIN_NOT_FOUND")
            selected[pid] = state
        allowed_units: list[str] = []
        unit_info: dict[str, tuple[str, bool]] = {}
        for pid in plugin_ids:
            st_obj, manifest = selected[pid]
            unit = manifest["service"]
            sig_status = st_obj.get("signatureStatus") if isinstance(st_obj, dict) else None
            expected_unit = resolve_manifest_diagnostics(manifest, plugin_id=pid, signature_status=sig_status)["unit"]
            unit_allowed = unit == expected_unit
            unit_info[pid] = (unit, unit_allowed)
            if unit_allowed:
                allowed_units.append(unit)
        statuses = (
            legacy._batch_inspect_services(allowed_units, eff_execute, extra_allowed_units=frozenset(allowed_units))
            if allowed_units else {}
        )
        packages = []
        for pid in plugin_ids:
            unit, unit_allowed = unit_info[pid]
            status = (statuses.get(unit, legacy._make_service_status(unit)) if unit_allowed
                      else legacy._make_service_status(unit, allowed=False))
            packages.append({
                "id": pid,
                "installedVersion": selected[pid][1]["version"],
                "service": unit,
                "serviceStatus": status,
                "managed": True,
                "status": "installed",
            })
        report = {"hub": {"version": legacy.HUB_VERSION}, "plugins": {"packages": packages},
                  "sectionStatus": {"plugins": "ok", "logs": "ok"}, "truncated": False, "truncationReasons": []}
    else:
        selected = legacy._read_states_readonly(root, uid) if scope == "all" else {}
        report = legacy.collect_diagnostics(installer=installer, root=root, user_id=uid, execute_system=execute_system)
    now = int(time.time())
    report.update(schemaVersion=3, generatedAt=datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  scope={"kind": scope, "pluginIds": plugin_ids},
                  options={"windowMinutes": window_minutes, "includeLogs": scope != "overview",
                           "maxBytes": PREVIEW_LIMIT, "maxRawBytes": RAW_LIMIT},
                  reviewNotice="仅采集所选范围；日志可能含业务信息，分享前请复核。"
                               "日志取当前仍保留的记录；无法读取、过滤或截断会在报告标明。")
    report["logs"] = {"enabled": scope != "overview", "windowMinutes": window_minutes, "entries": [],
                      "sources": [], "unitsQueried": [], "persistentFilesRead": [], "persistentOmittedFiles": [],
                      "omittedUnits": [], "droppedUnsafeCount": 0, "truncatedRecordCount": 0,
                      "unknownTimestampCount": 0, "rawBytes": 0, "scannedPersistentBytes": 0}
    try:
        def collect(spool):
            if scope != "overview":
                report["sectionStatus"]["logs"] = "ok"
                targets, persistent = _source_meta(report, selected, scope)
                _log_snapshot(report, root, targets, persistent, now, RawBudget(RAW_LIMIT), spool,
                              eff_execute or journal_chunks is not None,
                              journal_chunks or _journal_chunks,
                              PREVIEW_TIMEOUT if preview_filters is not None else CAPTURE_TIMEOUT,
                              preview_filters=preview_filters)

        if preview_filters is not None:
            spool = PreviewRows(report, preview_filters)
            collect(spool)
            yield report, spool, None
        else:
            hub_dir = root / "data/plugin/plugin-hub"
            work_parent = export_parent or (hub_dir if hub_dir.is_dir() else root)
            boundary = export_boundary if export_parent is not None else root
            if (boundary is None or not work_parent.is_relative_to(boundary)
                    or ".." in work_parent.relative_to(boundary).parts
                    or not legacy._has_non_symlink_ancestors(work_parent, boundary)):
                raise DiagnosticsError("诊断临时目录不可用", 503, "DIAGNOSTICS_STORAGE_UNAVAILABLE")
            report["options"]["temporaryStorage"] = "data_pool" if export_parent else "hub_data"
            # Both sorting runs and the ZIP use anonymous TemporaryFile
            # handles. No per-export directory is needed.
            spool = SortedRuns(work_parent)
            try:
                collect(spool)
                yield report, spool, work_parent
            finally:
                spool.close()
    except OSError as exc:
        raise DiagnosticsError("无法生成诊断临时文件，请检查可用空间后重试。",
                               503, "DIAGNOSTICS_STORAGE_UNAVAILABLE") from exc


@contextmanager
def capture_diagnostics(**options):
    # A client may finish receiving a response just before its capture
    # context closes temporary files. Give that short cleanup a chance to
    # complete, while still rejecting genuinely concurrent long captures.
    if not _CAPTURE_LOCK.acquire(timeout=0.25):
        raise DiagnosticsError("已有诊断正在生成，请稍后重试", 409, "DIAGNOSTICS_BUSY")
    try:
        with _capture_diagnostics(**options) as snapshot:
            yield snapshot
    finally:
        _CAPTURE_LOCK.release()


def _matches(row: dict, filters: dict) -> bool:
    return ((filters["level"] == "all" or row["level"] == filters["level"])
            and (not filters["source"] or row["source"] == filters["source"])
            and (not filters["keyword"] or filters["keyword"].casefold() in row["message"].casefold())
            and (not filters["from"] or _sort_timestamp(row["timestamp"]) >= _sort_timestamp(filters["from"]))
            and (not filters["to"] or bool(row["timestamp"]) and _sort_timestamp(row["timestamp"]) <= _sort_timestamp(filters["to"], end=True)))


def _pretty_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))


def _preview_too_large() -> DiagnosticsError:
    return DiagnosticsError("诊断概况过大，无法在单页内显示；请选择部分插件预览，或下载 ZIP。", 413,
                            "DIAGNOSTICS_TOO_LARGE")


def _compact_preview_metadata(report: dict) -> None:
    """Preserve summary/count inputs; only rich preview metadata is compacted."""
    def fields(value: dict, keys: tuple[str, ...]) -> dict:
        return {key: value[key] for key in keys if key in value}

    hub = report.get("hub")
    if isinstance(hub, dict):
        summary = fields(hub, ("version", "developerMode", "update", "autoUpdate", "recentOperations",
                               "unixSocket", "healthz", "services", "dependencyServices"))
        if "marketSources" in hub:
            summary["marketSources"] = [fields(item, ("id", "enabled", "cacheVerified"))
                                        for item in hub["marketSources"]]
        report["hub"] = summary
    plugins = report.get("plugins")
    if isinstance(plugins, dict):
        summary = fields(plugins, ("catalogAvailable", "catalogErrorCode", "officialAppCount",
                                   "installedCount", "unhealthyCount"))
        packages = []
        for pkg in plugins.get("packages", []):
            item = fields(pkg, ("id", "name", "status", "managed", "catalogVersion", "installedVersion", "service"))
            for field, keys in (("serviceStatus", ("unit", "allowed", "loadState", "activeState", "result",
                                                  "execMainStatus", "nRestarts")),
                                ("healthz", ("status", "reachable")), ("unixSocket", ("present", "proxyAccessible"))):
                if isinstance(pkg.get(field), dict):
                    item[field] = fields(pkg[field], keys)
            packages.append(item)
        summary["packages"] = packages
        report["plugins"] = summary
    preflight = report.get("preflight")
    if isinstance(preflight, dict):
        summary = fields(preflight, ("ok", "error", "summary"))
        summary["checks"] = [{**fields(check, ("id", "status")), "summary": str(check.get("summary") or "")[:80]}
                             for check in preflight.get("checks", [])]
        report["preflight"] = summary
    report["truncated"] = True
    report.setdefault("truncationReasons", []).append("preview_metadata_compacted")


def _preview_row_size(row: dict) -> int:
    pretty = json.dumps(row, ensure_ascii=False, indent=2)
    return len(pretty.encode("utf-8")) + (pretty.count("\n") + 1) * 6 + 2


_PREVIEW_CLIPPED_SUFFIX = "…（仅预览截短，完整采集结果请查看 ZIP）"


def _fit_preview_row(row: dict, budget: int) -> tuple[dict, int]:
    size = _preview_row_size(row)
    if size <= budget:
        return row, size
    # Match against the full sanitized message before this display-only
    # clipping. Preserve the same cursor key and do not skip long records.
    message = row["message"].removesuffix(_PREVIEW_CLIPPED_SUFFIX) if row.get("previewTruncated") else row["message"]
    clipped = {**row, "message": _PREVIEW_CLIPPED_SUFFIX, "previewTruncated": True}
    if _preview_row_size(clipped) > budget:
        raise _preview_too_large()
    lo, hi = 0, len(message)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        clipped["message"] = message[:mid] + _PREVIEW_CLIPPED_SUFFIX
        if _preview_row_size(clipped) <= budget:
            lo = mid
        else:
            hi = mid - 1
    clipped["message"] = message[:lo] + _PREVIEW_CLIPPED_SUFFIX
    return clipped, _preview_row_size(clipped)


class PreviewRows:
    """Select one latest page in memory; previews never spool the entire window."""
    def __init__(self, report: dict, filters: dict):
        self.filters = filters
        self.total = 0
        self.used = 0
        self.omitted = False
        self.rows: list[tuple[tuple[str, str, int], int, dict]] = []
        self.cutoff: tuple[str, str, int] | None = None
        self.sequence: dict[str, int] = {}
        # Reserve enough room for large (up to 64 KiB) messages, including
        # JSON escaping. Overview-only responses can retain richer metadata.
        meta_limit = PREVIEW_LIMIT // 3 if report["logs"].get("enabled", True) else PREVIEW_LIMIT - 2048
        if _pretty_size(report) > meta_limit:
            _compact_preview_metadata(report)
        self.budget = PREVIEW_LIMIT - _pretty_size(report) - 2048
        if self.budget <= 0:
            raise _preview_too_large()

    def add(self, row: dict) -> None:
        source = row["source"]
        number = self.sequence.get(source, 0)
        self.sequence[source] = number + 1
        if not _matches(row, self.filters):
            return
        self.total += 1
        key = (_sort_timestamp(row["timestamp"]), source, number)
        cursor = self.filters["cursor"]
        if cursor is not None and key >= cursor:
            return
        # The scan visits different sources in turn, not always in global time
        # order. Once an entry has been evicted, filling spare bytes with an
        # even older short entry would put the next cursor below the omitted
        # entry and skip it forever.
        if self.cutoff is not None and key <= self.cutoff:
            return
        row, size = _fit_preview_row(row, self.budget)
        heapq.heappush(self.rows, (key, size, row))
        self.used += size
        while len(self.rows) > PAGE_ROWS or self.used > self.budget:
            omitted_key, omitted_size, _ = heapq.heappop(self.rows)
            self.used -= omitted_size
            self.cutoff = omitted_key if self.cutoff is None else max(self.cutoff, omitted_key)
            self.omitted = True

    def finish(self, report: dict) -> dict:
        ordered = sorted(self.rows, reverse=True)
        # Full omission/source metadata is available only after collection.
        while True:
            report["logs"]["entries"] = [row for _, _, row in ordered]
            next_cursor = (base64.urlsafe_b64encode(_json_bytes(ordered[-1][0])).decode("ascii").rstrip("=")
                           if self.omitted and ordered else None)
            report["pagination"] = {"page": self.filters["page"], "pageSize": PAGE_ROWS,
                                    "totalEntries": self.total, "hasMore": bool(next_cursor), "nextCursor": next_cursor}
            actual_size = _pretty_size(report)
            if actual_size <= PREVIEW_LIMIT - 512:
                if any(row.get("previewTruncated") for _, _, row in ordered):
                    report["truncated"] = True
                    report.setdefault("truncationReasons", []).append("preview_record_size_limit")
                return report
            if not ordered:
                raise _preview_too_large()
            if len(ordered) == 1:
                key, size, row = ordered[0]
                row, size = _fit_preview_row(row, size - (actual_size - (PREVIEW_LIMIT - 512)) - 64)
                ordered[0] = (key, size, row)
                continue
            ordered.pop()
            self.omitted = True


def page_diagnostics(report: dict, spool: PreviewRows, filters: dict) -> dict:
    return spool.finish(report)


def build_zip(report: dict, spool: SortedRuns, work: Path) -> BinaryIO:
    archive = tempfile.TemporaryFile("w+b", dir=work)
    try:
        _write_zip(archive, report, spool, work)
        # JSON and TXT have both been generated from the same snapshot.
        # Drop the sorting runs before transferring or staging the ZIP.
        spool.close()
        archive.seek(0)
        return archive
    except Exception:
        archive.close()
        raise


def _write_zip(archive: BinaryIO, report: dict, spool: SortedRuns, work: Path | None = None) -> None:
    txt_dir = work if work is not None else spool.path
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as zf:
        metadata = {key: value for key, value in report.items() if key != "logs"}
        logs = {key: value for key, value in report["logs"].items() if key != "entries"}
        with tempfile.TemporaryFile("w+b", dir=txt_dir) as txt_tmp:
            txt_tmp.write((json.dumps(report, ensure_ascii=False, indent=2) + "\n\n日志记录（按时间、来源）\n").encode("utf-8"))
            with zf.open("diagnostics.json", "w") as f:
                f.write(_json_bytes(metadata)[:-1] + b',"logs":' + _json_bytes(logs)[:-1] + b',"entries":[')
                first = True
                for line in spool.entries():
                    if not first:
                        f.write(b",\n")
                    first = False
                    f.write(line)
                    row = json.loads(line)
                    clipped = " [单条已截断]" if row["truncated"] else ""
                    txt_tmp.write(
                        f"{row['timestamp'] or '时间未知'} [{row['level']}] [{row['source']}/{row['origin']}] {row['message']}{clipped}\n".encode("utf-8")
                    )
                f.write(b"]}}\n")
            txt_tmp.seek(0)
            with zf.open("diagnostics.txt", "w") as f:
                while chunk := txt_tmp.read(CHUNK_BYTES):
                    f.write(chunk)
