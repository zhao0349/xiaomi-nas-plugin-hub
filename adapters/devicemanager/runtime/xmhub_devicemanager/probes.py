"""External CLI probe runners for physical drives (lsblk/smartctl) and Docker."""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable
from typing import Any

from .common import PHYSICAL_DISK_RE, _as_dict, _dm_log, _parse_smart_power_state
from .host_metrics import _extract_ata_attr


def probe_drives(
    *,
    cmd_runner: Callable[[list[str], float], tuple[int, str, str]],
    smartctl_bin: str,
    drive_ttl_sec: int,
    strict_nocheck: bool,
    supports_strict_ata_nocheck: Callable[[str, dict[str, Any]], bool],
    logger: logging.Logger | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Probe physical disks via lsblk + smartctl and return (cacheable, payload)."""
    unavailable = {
        "available": False,
        "cachedAtMs": None,
        "ttlSec": drive_ttl_sec,
        "standbyProtected": True,
        "items": [],
    }
    rc, out, _err = cmd_runner(
        ["lsblk", "-b", "-J", "-o", "NAME,TYPE,SIZE,MODEL,SERIAL,ROTA,TRAN"],
        5.0,
    )
    if rc != 0 or not out.strip():
        _dm_log(logger, logging.WARNING, "drive_probe_failed", cmd="lsblk", rc=rc)
        return False, unavailable

    try:
        parsed_lsblk = json.loads(out)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return False, unavailable
    block_devices = parsed_lsblk.get("blockdevices") if isinstance(parsed_lsblk, dict) else None
    if block_devices is None:
        block_devices = []
    if not isinstance(block_devices, list):
        return False, unavailable

    nocheck_arg = "standby,0,2" if strict_nocheck else "standby,0"
    items: list[dict[str, Any]] = []
    for blk in block_devices:
        if not isinstance(blk, dict):
            continue
        name = str(blk.get("name") or "")
        if blk.get("type") != "disk" or not PHYSICAL_DISK_RE.fullmatch(name):
            continue
        if strict_nocheck and not supports_strict_ata_nocheck(name, blk):
            # Non-ATA transports (e.g. NVMe/USB/unknown) have no smartctl STATUS2
            # non-waking guarantee; skip deep SMART read during unattended background sampling.
            smart: dict[str, Any] = {}
            power_state = "unknown"
            standby = False
            ignore_smart = True
        else:
            s_rc, s_out, _s_err = cmd_runner(
                [smartctl_bin, "-n", nocheck_arg, "-H", "-A", "-i", "-j", f"/dev/{name}"],
                8.0,
            )
            try:
                smart = json.loads(s_out) if s_out.strip() else {}
            except (json.JSONDecodeError, ValueError, RecursionError):
                smart = {}
            if not isinstance(smart, dict):
                smart = {}

            power_state = _parse_smart_power_state(s_rc, smart)
            standby = power_state == "standby"
            ignore_smart = standby or (strict_nocheck and power_state != "active")
            if not standby and s_rc not in (0, 2) and not smart:
                _dm_log(logger, logging.WARNING, "drive_probe_failed", cmd="smartctl", device=name, rc=s_rc)

        raw_cap = _as_dict(smart.get("user_capacity")).get("bytes")
        if raw_cap is None:
            raw_cap = blk.get("size")
        if isinstance(raw_cap, bool):
            cap_bytes: int | None = None
        elif isinstance(raw_cap, int):
            cap_bytes = raw_cap if raw_cap >= 0 else None
        elif isinstance(raw_cap, float):
            cap_bytes = int(raw_cap) if math.isfinite(raw_cap) and raw_cap >= 0 else None
        elif isinstance(raw_cap, str) and raw_cap.isascii() and raw_cap.isdigit():
            cap_bytes = int(raw_cap)
        else:
            cap_bytes = None

        raw_temp = None if ignore_smart else _as_dict(smart.get("temperature")).get("current")
        temp_c: float | None = (
            float(raw_temp)
            if isinstance(raw_temp, (int, float))
            and not isinstance(raw_temp, bool)
            and math.isfinite(float(raw_temp))
            else None
        )
        if temp_c is None and not ignore_smart:
            nvme_temp = _as_dict(smart.get("nvme_smart_health_information_log")).get("temperature")
            if (
                isinstance(nvme_temp, (int, float))
                and not isinstance(nvme_temp, bool)
                and math.isfinite(float(nvme_temp))
            ):
                temp_c = float(nvme_temp)

        raw_passed = None if ignore_smart else _as_dict(smart.get("smart_status")).get("passed")
        smart_passed = raw_passed if type(raw_passed) is bool else None
        smart_avail = bool(not ignore_smart and (smart_passed is not None or temp_c is not None))

        raw_rot = smart.get("rotation_rate")
        rot_rate = raw_rot if type(raw_rot) is int and raw_rot >= 0 else None

        raw_poh = None if ignore_smart else _as_dict(smart.get("power_on_time")).get("hours")
        if isinstance(raw_poh, bool):
            poh_hours: int | None = None
        elif isinstance(raw_poh, int):
            poh_hours = raw_poh if raw_poh >= 0 else None
        elif isinstance(raw_poh, float) and math.isfinite(raw_poh) and raw_poh >= 0:
            poh_hours = int(raw_poh)
        else:
            poh_hours = None

        effective_power_state = (
            "standby"
            if standby
            else (
                "active"
                if (power_state == "active" or (not strict_nocheck and smart_avail))
                else "unknown"
            )
        )
        items.append(
            {
                "device": f"/dev/{name}",
                "model": str(smart.get("model_name") or blk.get("model") or "").strip() or "未知型号",
                "serial": str(smart.get("serial_number") or blk.get("serial") or "").strip(),
                "capacityBytes": cap_bytes,
                "rotationRate": rot_rate,
                "standby": standby,
                "powerState": effective_power_state,
                "smartAvailable": smart_avail,
                "smartPassed": smart_passed,
                "temperatureCelsius": temp_c,
                "powerOnHours": poh_hours,
                "reallocatedSectors": _extract_ata_attr(smart, 5) if not ignore_smart else None,
                "pendingSectors": _extract_ata_attr(smart, 197) if not ignore_smart else None,
                "offlineUncorrectable": _extract_ata_attr(smart, 198) if not ignore_smart else None,
                "crcErrors": _extract_ata_attr(smart, 199) if not ignore_smart else None,
            }
        )

    return True, {
        "available": True,
        "cachedAtMs": None,
        "ttlSec": drive_ttl_sec,
        "standbyProtected": True,
        "items": items,
    }


def probe_docker_stats(
    cmd_runner: Callable[[list[str], float], tuple[int, str, str]],
    docker_bin: str,
) -> dict[str, dict[str, str]]:
    """Run `docker stats --no-stream` and parse per-container resource usage."""
    rc, out, _err = cmd_runner(
        [docker_bin, "stats", "--no-stream", "--format", "{{json .}}"],
        8.0,
    )
    stats_map: dict[str, dict[str, str]] = {}
    if rc == 0 and out.strip():
        for line in out.splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            name = str(row.get("Name") or "").strip().lstrip("/")
            if not name:
                continue
            stats_map[name] = {
                "cpuPercent": str(row.get("CPUPerc") or ""),
                "memoryPercent": str(row.get("MemPerc") or ""),
                "memoryUsage": str(row.get("MemUsage") or ""),
                "networkIo": str(row.get("NetIO") or ""),
                "blockIo": str(row.get("BlockIO") or ""),
                "pids": str(row.get("PIDs") or ""),
            }
    return stats_map


def probe_docker_containers(
    *,
    cmd_runner: Callable[[list[str], float], tuple[int, str, str]],
    docker_bin: str,
    stats_ttl_sec: int,
    wall_clock: Callable[[], float],
    get_docker_stats: Callable[[], tuple[dict[str, dict[str, str]], int | None]],
    logger: logging.Logger | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Probe Docker containers, merge running stats, and query engine version."""
    rc, out, _err = cmd_runner(
        [docker_bin, "ps", "-a", "--format", "{{json .}}"],
        5.0,
    )
    if rc != 0:
        _dm_log(logger, logging.WARNING, "docker_probe_failed", cmd="docker_ps", rc=rc)
        return False, {
            "available": False,
            "cachedAtMs": None,
            "statsTtlSec": stats_ttl_sec,
            "serviceActive": False,
            "version": None,
            "error": "docker unavailable",
            "counts": {"total": 0, "running": 0, "exited": 0, "other": 0},
            "containers": [],
        }

    raw_containers: list[dict[str, Any]] = []
    container_aliases: list[list[str]] = []
    counts = {"total": 0, "running": 0, "exited": 0, "other": 0}
    for line in out.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        cnames = [
            part.strip().lstrip("/")
            for part in str(row.get("Names") or "").split(",")
            if part.strip().lstrip("/")
        ]
        name = cnames[0] if cnames else ""
        state = str(row.get("State") or "").strip().lower()
        counts["total"] += 1
        if state == "running":
            counts["running"] += 1
        elif state == "exited":
            counts["exited"] += 1
        else:
            counts["other"] += 1
        container_aliases.append(cnames)
        raw_containers.append(
            {
                "id": str(row.get("ID") or ""),
                "name": name,
                "image": str(row.get("Image") or ""),
                "state": state,
                "status": str(row.get("Status") or ""),
                "ports": str(row.get("Ports") or ""),
                "runningFor": str(row.get("RunningFor") or ""),
                "system": any(n.lower() == "miot_central" for n in cnames),
                "stats": None,
            }
        )

    stats_map: dict[str, dict[str, str]] = {}
    cached_ms: int | None = int(wall_clock() * 1000)
    if counts["running"] > 0:
        stats_map, cached_ms = get_docker_stats()
        for container, cnames in zip(raw_containers, container_aliases):
            if container["state"] == "running":
                container["stats"] = next(
                    (stats_map[n] for n in cnames if n in stats_map),
                    None,
                )

    ver_rc, ver_out, _ = cmd_runner(
        [docker_bin, "version", "--format", "{{.Server.Version}}"],
        3.0,
    )
    version = ver_out.strip() if ver_rc == 0 and ver_out.strip() else None

    return True, {
        "available": True,
        "cachedAtMs": cached_ms,
        "statsTtlSec": stats_ttl_sec,
        "serviceActive": True,
        "version": version,
        "error": None,
        "counts": counts,
        "containers": raw_containers,
    }
