"""Read-only host, procfs, systemd, Unix socket, /healthz, and journald collectors."""

from __future__ import annotations

import json
import os
import re
import selectors
import shutil
import stat
import subprocess
import time
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import grp
except ImportError:  # pragma: no cover - non-POSIX fallback (e.g. Windows dev tests)
    grp = None  # type: ignore[assignment]

from .manifest import PLUGIN_ID_RE, resolve_manifest_diagnostics
from .security import SecurityBoundaryError, read_regular_file_bytes
from .diagnostics_redaction import (
    _LEGACY_FIRST_PARTY_UNITS,
    BOOT_RESTORE_SYSLOG_TAG,
    BOOT_RESTORE_SYSLOG_TARGET,
    DEPENDENCY_DIAGNOSTIC_UNITS,
    EXTERNAL_SERVICE_UNIT_RE,
    HUB_CORE_DIAGNOSTIC_UNITS,
    MAX_DIAGNOSTICS_BYTES,
    MAX_FULL_DIAGNOSTICS_BYTES,
    MAX_LOG_FETCH_ENTRIES_PER_UNIT,
    PER_PLUGIN_HEALTHZ_TIMEOUT_SEC,
    sanitize_diagnostic_text,
)

def _is_regular_present(path: Path) -> bool:
    return not path.is_symlink() and path.is_file()


def _has_non_symlink_ancestors(target: Path, stop_at: Path) -> bool:
    curr = target
    while True:
        if curr.is_symlink():
            return False
        if curr == stop_at or curr.parent == curr:
            return True
        curr = curr.parent


def _read_json_safe(
    path: Path,
    *,
    stop_at: Path | None = None,
    max_bytes: int = 256 * 1024,
    read_file_fn: Callable[..., bytes] = read_regular_file_bytes,
) -> tuple[Any, str | None]:
    if path.is_symlink():
        return None, "unsafe_symlink"
    if stop_at is not None and not _has_non_symlink_ancestors(path.parent, stop_at):
        return None, "unsafe_symlink"
    if not path.is_file():
        return None, "absent"
    try:
        raw = read_file_fn(path, max_bytes=max_bytes)
        return json.loads(raw.decode("utf-8")), None
    except SecurityBoundaryError as exc:
        return None, exc.code
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, type(exc).__name__


def _read_os_release_allowlist(resolved_root: Path) -> dict[str, str]:
    target = resolved_root / "etc/os-release"
    out: dict[str, str] = {}
    # Linux permits /etc/os-release to be a link to the standard fallback.
    # Read that known file directly; do not follow arbitrary link targets.
    if target.is_symlink() or not target.is_file():
        target = resolved_root / "usr/lib/os-release"
    if not _has_non_symlink_ancestors(target, stop_at=resolved_root) or not target.is_file():
        return out
    try:
        text = read_regular_file_bytes(target, max_bytes=16 * 1024).decode("utf-8", errors="replace")
    except (OSError, SecurityBoundaryError):
        return out
    for line in text.splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k in ("ID", "VERSION_ID", "PRETTY_NAME"):
            out[k] = v.strip().strip('"').strip("'")[:96]
    return out


def _read_proc_mem_allowlist() -> dict[str, int] | None:
    meminfo = Path("/proc/meminfo")
    if meminfo.is_symlink() or not meminfo.is_file():
        return None
    try:
        text = meminfo.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    out: dict[str, int] = {}
    for line in text.splitlines():
        for key, out_key in (("MemTotal:", "totalBytes"), ("MemAvailable:", "availableBytes")):
            if line.startswith(key):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    out[out_key] = int(parts[1]) * 1024
    return out or None


def _read_proc_uptime_sec() -> int | None:
    uptime_path = Path("/proc/uptime")
    if uptime_path.is_symlink() or not uptime_path.is_file():
        return None
    try:
        text = uptime_path.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            return None
        return max(0, int(float(text.split()[0])))
    except (OSError, ValueError):
        return None


def _read_proc_loadavg() -> dict[str, float] | None:
    load_path = Path("/proc/loadavg")
    if load_path.is_symlink() or not load_path.is_file():
        return None
    try:
        parts = load_path.read_text(encoding="utf-8", errors="replace").split()
        if len(parts) < 3:
            return None
        return {
            "1m": round(float(parts[0]), 2),
            "5m": round(float(parts[1]), 2),
            "15m": round(float(parts[2]), 2),
        }
    except (OSError, ValueError):
        return None


def _read_proc_pool0_mount() -> tuple[bool, str | None]:
    """Check /proc/mounts without touching /nas/pool0 so sleeping HDDs are never woken."""
    mounts_path = Path("/proc/mounts")
    if mounts_path.is_symlink() or not mounts_path.is_file():
        return False, None
    try:
        text = mounts_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False, None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[1] == "/nas/pool0":
            return True, parts[2][:48] or None
    return False, None


def _safe_disk_usage(path: Path) -> dict[str, int] | None:
    try:
        if path.is_symlink() or not path.exists():
            return None
        usage = shutil.disk_usage(path)
        return {
            "totalBytes": int(usage.total),
            "freeBytes": int(usage.free),
        }
    except OSError:
        return None


def _is_allowed_managed_unit(
    unit_name: Any,
    plugin_id: str | None = None,
    *,
    manifest: dict[str, Any] | None = None,
    signature_status: str | None = None,
) -> bool:
    if not isinstance(unit_name, str) or not unit_name:
        return False
    if plugin_id and PLUGIN_ID_RE.fullmatch(plugin_id):
        expected = resolve_manifest_diagnostics(
            manifest,
            plugin_id=plugin_id,
            signature_status=signature_status,
        )["unit"]
        return unit_name == expected
    return unit_name in HUB_CORE_DIAGNOSTIC_UNITS or unit_name in _LEGACY_FIRST_PARTY_UNITS


def _is_allowed_log_target(
    target: Any,
    *,
    extra_allowed_units: set[str] | frozenset[str] = frozenset(),
) -> bool:
    if not isinstance(target, str) or not target:
        return False
    return (
        target in HUB_CORE_DIAGNOSTIC_UNITS
        or target in _LEGACY_FIRST_PARTY_UNITS
        or target in extra_allowed_units
        or target == BOOT_RESTORE_SYSLOG_TARGET
        or bool(EXTERNAL_SERVICE_UNIT_RE.fullmatch(target))
    )


def _parse_optional_int(raw: Any, *, min_value: int | None = None, max_exclusive: int | None = None) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text or not re.fullmatch(r"-?\d+", text):
            return None
        val = int(text)
    else:
        return None
    if min_value is not None and val < min_value:
        return None
    if max_exclusive is not None and val >= max_exclusive:
        return None
    return val


def _make_service_status(
    unit: str | None,
    *,
    load_state: str | None = None,
    active_state: str = "unknown",
    sub_state: str | None = None,
    result: str | None = None,
    exec_main_status: int | None = None,
    n_restarts: int | None = None,
    memory_current_bytes: int | None = None,
    allowed: bool | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "unit": unit,
        "loadState": load_state,
        "activeState": active_state or "unknown",
        "subState": sub_state,
        "result": result,
        "execMainStatus": exec_main_status,
        "nRestarts": n_restarts,
        "memoryCurrentBytes": memory_current_bytes,
    }
    if allowed is False:
        out["allowed"] = False
    return out


def _normalize_service_inspector_result(unit_name: str, raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        active = str(raw.get("activeState") or raw.get("active") or "unknown").strip() or "unknown"
        return _make_service_status(
            unit_name,
            load_state=str(raw["loadState"]).strip() if raw.get("loadState") else None,
            active_state=active,
            sub_state=str(raw["subState"]).strip() if raw.get("subState") else None,
            result=str(raw["result"]).strip() if raw.get("result") else None,
            exec_main_status=_parse_optional_int(raw.get("execMainStatus")),
            n_restarts=_parse_optional_int(raw.get("nRestarts"), min_value=0),
            memory_current_bytes=_parse_optional_int(
                raw.get("memoryCurrentBytes"), min_value=0, max_exclusive=(1 << 62)
            ),
        )
    if isinstance(raw, str):
        return _make_service_status(unit_name, active_state=raw.strip() or "unknown")
    return _make_service_status(unit_name)


def _parse_systemctl_show_output(stdout: str, requested_units: list[str]) -> dict[str, dict[str, Any]]:
    blocks: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in stdout.splitlines():
        if not line.strip():
            if current:
                blocks.append(current)
                current = {}
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            current[k.strip()] = v.strip()
    if current:
        blocks.append(current)

    by_id: dict[str, dict[str, str]] = {}
    for idx, block in enumerate(blocks):
        unit_id = block.get("Id")
        if unit_id and unit_id in requested_units:
            by_id[unit_id] = block
        elif idx < len(requested_units) and requested_units[idx] not in by_id:
            by_id[requested_units[idx]] = block

    parsed: dict[str, dict[str, Any]] = {}
    for unit in requested_units:
        block = by_id.get(unit)
        if not block:
            parsed[unit] = _make_service_status(unit)
            continue
        parsed[unit] = _make_service_status(
            unit,
            load_state=block.get("LoadState") or None,
            active_state=block.get("ActiveState") or "unknown",
            sub_state=block.get("SubState") or None,
            result=block.get("Result") or None,
            exec_main_status=_parse_optional_int(block.get("ExecMainStatus")),
            n_restarts=_parse_optional_int(block.get("NRestarts"), min_value=0),
            memory_current_bytes=_parse_optional_int(
                block.get("MemoryCurrent"), min_value=0, max_exclusive=(1 << 62)
            ),
        )
    return parsed


def _batch_inspect_services(
    units: list[str],
    execute_system: bool,
    *,
    extra_allowed_units: set[str] | frozenset[str] = frozenset(),
) -> dict[str, dict[str, Any]]:
    allowed_set = (
        HUB_CORE_DIAGNOSTIC_UNITS
        | _LEGACY_FIRST_PARTY_UNITS
        | set(DEPENDENCY_DIAGNOSTIC_UNITS.values())
        | set(extra_allowed_units)
    )
    deduped: list[str] = []
    seen: set[str] = set()
    for u in units:
        if u in seen:
            continue
        if u in allowed_set or EXTERNAL_SERVICE_UNIT_RE.fullmatch(u):
            seen.add(u)
            deduped.append(u)
    results = {u: _make_service_status(u) for u in deduped}
    if not execute_system or not deduped:
        return results
    try:
        res = subprocess.run(
            [
                "systemctl",
                "show",
                "--no-pager",
                "--property=Id,LoadState,ActiveState,SubState,Result,ExecMainStatus,NRestarts,MemoryCurrent",
                *deduped,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3.0,
            check=False,
        )
        if res.stdout:
            return _parse_systemctl_show_output(res.stdout, deduped)
    except (OSError, subprocess.SubprocessError):
        pass
    return results


def _resolve_host_path(resolved_root: Path, posix_path: str) -> Path:
    return resolved_root / posix_path.lstrip("/")


def _inspect_unix_socket(
    resolved_root: Path,
    sock_posix: str,
    *,
    proxy_user: str = "www-data",
) -> dict[str, Any]:
    """Inspect a Unix socket against the identity of the proxy that actually connects to it.

    ``proxy_user="www-data"`` covers sockets reached directly by Nginx workers. SDK
    ``unix-http`` plugins listen on ``/run/xmhub-<id>/http.sock`` with mode 0600 by design
    and are only reached through the root-run Hub gateway, so ``proxy_user="root"``
    treats any present socket as reachable instead of applying the www-data rule.
    """
    host_sock = _resolve_host_path(resolved_root, sock_posix)
    out: dict[str, Any] = {
        "path": sock_posix,
        "present": False,
        "mode": None,
        "group": None,
        "proxyUser": proxy_user,
        "proxyAccessible": False,
    }
    if not _has_non_symlink_ancestors(host_sock.parent, resolved_root) or host_sock.is_symlink():
        return out
    try:
        st = os.lstat(host_sock)
    except OSError:
        return out
    if not stat.S_ISSOCK(st.st_mode):
        return out
    sock_mode = stat.S_IMODE(st.st_mode)
    group_name: str | None = None
    if grp is not None:
        try:
            group_name = grp.getgrgid(st.st_gid).gr_name
        except KeyError:
            group_name = str(st.st_gid)
    else:
        group_name = str(st.st_gid)

    parent_traversable = False
    try:
        pst = os.lstat(host_sock.parent)
        p_mode = stat.S_IMODE(pst.st_mode)
        parent_group: str | None = None
        if grp is not None:
            try:
                parent_group = grp.getgrgid(pst.st_gid).gr_name
            except KeyError:
                parent_group = None
        parent_traversable = bool(p_mode & stat.S_IXOTH) or (
            parent_group == "www-data" and bool(p_mode & stat.S_IXGRP)
        )
    except OSError:
        parent_traversable = False

    sock_rw = bool((sock_mode & 0o006) == 0o006) or (
        group_name == "www-data" and bool((sock_mode & 0o060) == 0o060)
    )
    out.update(
        {
            "present": True,
            "mode": f"{sock_mode:04o}",
            "group": group_name,
            "proxyAccessible": True if proxy_user == "root" else bool(parent_traversable and sock_rw),
        }
    )
    return out


def _safe_health_path(raw_path: Any) -> str:
    if isinstance(raw_path, str) and raw_path.startswith("/") and not any(
        ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw_path
    ):
        return raw_path[:128]
    return "/healthz"


def _normalize_healthz_result(
    raw: Any,
    *,
    default_status: str = "error",
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {
            "status": default_status,
            "reachable": None,
            "httpStatus": None,
            "latencyMs": None,
            "deferUpdate": None,
            "deferReason": None,
            "error": "invalid_probe_result",
        }
    status = str(raw.get("status") or default_status)
    http_status = _parse_optional_int(raw.get("httpStatus"), min_value=100, max_exclusive=600)
    latency_ms = _parse_optional_int(raw.get("latencyMs"), min_value=0)
    reachable = raw.get("reachable") if isinstance(raw.get("reachable"), bool) else None
    defer_update = raw.get("deferUpdate") if isinstance(raw.get("deferUpdate"), bool) else None
    defer_reason = sanitize_diagnostic_text(raw.get("deferReason"), max_chars=120) if defer_update else None
    error = sanitize_diagnostic_text(raw.get("error"), max_chars=120)
    return {
        "status": status,
        "reachable": reachable,
        "httpStatus": http_status,
        "latencyMs": latency_ms,
        "deferUpdate": defer_update,
        "deferReason": defer_reason,
        "error": error,
    }


def _default_healthz_prober(sock_posix: str, health_path: str, timeout_sec: float) -> dict[str, Any]:
    sock_path = Path(sock_posix)
    if sock_path.is_symlink() or not sock_path.is_socket():
        return {
            "status": "socket_missing",
            "reachable": False,
            "httpStatus": None,
            "latencyMs": None,
            "deferUpdate": None,
            "deferReason": None,
            "error": None,
        }
    req_path = _safe_health_path(health_path)
    started = time.monotonic()
    conn: Any = None
    try:
        if _UNIX_CONNECTION_CLS is None:
            raise RuntimeError("UnixConnection not registered")
        conn = _UNIX_CONNECTION_CLS("localhost", timeout=timeout_sec, socket_path=str(sock_path))
        conn.request("GET", req_path, headers={"Host": "localhost"})
        resp = conn.getresponse()
        body = resp.read(8192)
        latency_ms = max(0, int(round((time.monotonic() - started) * 1000)))
        parsed: dict[str, Any] | None = None
        try:
            cand = json.loads(body.decode("utf-8"))
            if isinstance(cand, dict):
                parsed = cand
        except (UnicodeDecodeError, ValueError):
            parsed = None

        if 200 <= resp.status < 300:
            ok_flag = parsed.get("ok") if parsed and isinstance(parsed.get("ok"), bool) else True
            defer = parsed.get("deferUpdate") is True if parsed else False
            reason = parsed.get("deferReason") if parsed and defer else None
            return {
                "status": "ok" if ok_flag else "unhealthy",
                "reachable": True,
                "httpStatus": int(resp.status),
                "latencyMs": latency_ms,
                "deferUpdate": defer,
                "deferReason": sanitize_diagnostic_text(reason, max_chars=120) if defer else None,
                "error": None if ok_flag else "health_reported_not_ok",
            }
        return {
            "status": "unhealthy",
            "reachable": True,
            "httpStatus": int(resp.status),
            "latencyMs": latency_ms,
            "deferUpdate": None,
            "deferReason": None,
            "error": f"HTTP {resp.status}",
        }
    except Exception as exc:
        latency_ms = max(0, int(round((time.monotonic() - started) * 1000)))
        return {
            "status": "error",
            "reachable": False,
            "httpStatus": None,
            "latencyMs": latency_ms,
            "deferUpdate": None,
            "deferReason": None,
            "error": type(exc).__name__,
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _journal_output_chunks(args: list[str], end: float):
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        assert proc.stdout is not None
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remain = end - time.monotonic()
                    if remain <= 0 or not selector.select(remain):
                        raise TimeoutError("journal timeout")
                    data = os.read(proc.stdout.fileno(), 64 * 1024)
                    if not data:
                        break
                    yield data
            if proc.wait(timeout=max(0.01, end - time.monotonic())):
                raise subprocess.CalledProcessError(proc.returncode, args)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def _default_log_runner(
    target: str,
    window_minutes: int,
    timeout_sec: float,
    *,
    max_entries: int = MAX_LOG_FETCH_ENTRIES_PER_UNIT,
    extra_allowed_units: set[str] | frozenset[str] = frozenset(),
    journal_output_chunks_fn: Callable[..., Any] = _journal_output_chunks,
    max_diagnostics_bytes: int = MAX_DIAGNOSTICS_BYTES,
    max_full_diagnostics_bytes: int = MAX_FULL_DIAGNOSTICS_BYTES,
    max_log_fetch_entries_per_unit: int = MAX_LOG_FETCH_ENTRIES_PER_UNIT,
) -> subprocess.CompletedProcess[str]:
    if not _is_allowed_log_target(target, extra_allowed_units=extra_allowed_units):
        raise ValueError(f"Disallowed diagnostic log target: {target}")
    bounded_entries = str(max(1, int(max_entries)))
    if target == BOOT_RESTORE_SYSLOG_TARGET:
        cmd = [
            "journalctl",
            "--no-pager",
            "--output=json",
            "-b",
            f"--identifier={BOOT_RESTORE_SYSLOG_TAG}",
            "-n",
            bounded_entries,
        ]
    elif target == "xiaomi-plugin-hub-restore.service":
        cmd = [
            "journalctl",
            "--no-pager",
            "--output=json",
            "-b",
            f"--unit={target}",
            "-n",
            bounded_entries,
        ]
    else:
        cmd = [
            "journalctl",
            "--no-pager",
            "--output=json",
            f"--unit={target}",
            f"--since=-{int(window_minutes)}m",
            "-n",
            bounded_entries,
        ]
    # Read newest first so the byte cap keeps the latest failure, not the oldest rows.
    cmd.append("--reverse")
    limit = (
        max_full_diagnostics_bytes
        if max_entries > max_log_fetch_entries_per_unit + 1
        else max_diagnostics_bytes
    )
    output = bytearray()
    reason = ""
    try:
        with closing(journal_output_chunks_fn(cmd, time.monotonic() + timeout_sec)) as chunks:
            for chunk in chunks:
                if len(output) + len(chunk) > limit:
                    output.extend(chunk[:limit - len(output)])
                    last = output.rfind(b"\n")
                    del output[last + 1:]
                    reason = "byte_limit"
                    break
                output.extend(chunk)
    except subprocess.CalledProcessError as exc:
        return subprocess.CompletedProcess(cmd, exc.returncode, "", "")
    # Keep the legacy output chronological; only LF delimits JSON journal records.
    lines = output.decode("utf-8", "replace").removesuffix("\n").split("\n")
    lines.reverse()
    if output.endswith(b"\n"):
        lines.append("")
    return subprocess.CompletedProcess(cmd, 0, "\n".join(lines), reason)


def _format_journal_timestamp(raw_usec: Any) -> str:
    try:
        usec = int(str(raw_usec))
        return datetime.fromtimestamp(usec / 1_000_000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


_UNIX_CONNECTION_CLS: Any = None


def register_unix_connection(cls: Any) -> None:
    """Bind native_entry.UnixConnection from hub.diagnostics without creating an import cycle."""
    global _UNIX_CONNECTION_CLS
    _UNIX_CONNECTION_CLS = cls


def _probe_socket_healthz(
    *,
    resolved_root: Path,
    sock_posix: str,
    health_path: str,
    eff_execute: bool,
    healthz_prober: Callable[[str, str, float], dict[str, Any]] | None,
    deadline_monotonic: float,
    proxy_user: str = "www-data",
) -> tuple[dict[str, Any], dict[str, Any]]:
    sock_info = _inspect_unix_socket(resolved_root, sock_posix, proxy_user=proxy_user)
    if healthz_prober is None and not eff_execute:
        return sock_info, {
            "status": "skipped_offline",
            "reachable": None,
            "httpStatus": None,
            "latencyMs": None,
            "deferUpdate": None,
            "deferReason": None,
            "error": None,
        }
    remaining = deadline_monotonic - time.monotonic()
    if remaining <= 0.05:
        return sock_info, {
            "status": "skipped_deadline",
            "reachable": None,
            "httpStatus": None,
            "latencyMs": None,
            "deferUpdate": None,
            "deferReason": None,
            "error": None,
        }
    if healthz_prober is None and not sock_info["present"]:
        return sock_info, {
            "status": "socket_missing",
            "reachable": False,
            "httpStatus": None,
            "latencyMs": None,
            "deferUpdate": None,
            "deferReason": None,
            "error": None,
        }
    timeout_sec = min(PER_PLUGIN_HEALTHZ_TIMEOUT_SEC, remaining)
    prober = healthz_prober or _default_healthz_prober
    try:
        raw = prober(sock_posix, _safe_health_path(health_path), timeout_sec)
        return sock_info, _normalize_healthz_result(raw, default_status="error")
    except Exception as exc:
        return sock_info, {
            "status": "error",
            "reachable": False,
            "httpStatus": None,
            "latencyMs": None,
            "deferUpdate": None,
            "deferReason": None,
            "error": type(exc).__name__,
        }
