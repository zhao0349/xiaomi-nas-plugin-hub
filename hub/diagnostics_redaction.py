"""Diagnostics constants, dual-stage log redaction, and waterfill size budgeting."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from http import HTTPStatus
from typing import Any

from .log_utils import SECRET_FIELD_PATTERN, redact_secret_fields, redact_url_queries
from .manifest import LEGACY_V16_MANIFEST_FALLBACKS, PLUGIN_ID_RE
from .security import SecurityBoundaryError

DIAGNOSTICS_SCHEMA_VERSION = 2
MAX_DIAGNOSTICS_BYTES = 512 * 1024
MAX_FULL_DIAGNOSTICS_BYTES = 16 * 1024 * 1024
MIN_LOG_WINDOW_MINUTES = 5
MAX_LOG_WINDOW_MINUTES = 180
DEFAULT_LOG_WINDOW_MINUTES = 60
MAX_LOG_FETCH_ENTRIES_PER_UNIT = 2000
MAX_FULL_LOG_FETCH_ENTRIES_PER_UNIT = 20000
MAX_LOG_MESSAGE_CHARS = 320
PER_UNIT_LOG_TIMEOUT_SEC = 2.5
TOTAL_LOG_DEADLINE_SEC = 10.0
FULL_PER_UNIT_LOG_TIMEOUT_SEC = 5.0
FULL_TOTAL_LOG_DEADLINE_SEC = 25.0
PER_PLUGIN_HEALTHZ_TIMEOUT_SEC = 1.0
TOTAL_HEALTHZ_DEADLINE_SEC = 4.0
MAX_RECENT_OPERATIONS = 10
MAX_AUTO_UPDATE_PAUSED = 10
MAX_AUTO_UPDATE_HISTORY = 5
MAX_PERSISTENT_TAIL_BYTES_PER_FILE = 256 * 1024
JOURNAL_LOG_BASE_RATIO = 0.70
_PERSISTENT_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\s+\[([A-Z]+)\]\s+\[([a-z0-9-]+)\]\s+(.*)$"
)
_LEVEL_TO_PRIORITY: dict[str, str] = {
    "CRITICAL": "2",
    "ERROR": "3",
    "WARNING": "4",
    "WARN": "4",
    "INFO": "6",
    "DEBUG": "7",
}

HUB_CORE_DIAGNOSTIC_UNITS = frozenset({
    "xiaomi-plugin-hub.service",
    "xiaomi-plugin-hub-restore.service",
    "xiaomi-plugin-hub-update.service",
})
_LEGACY_FIRST_PARTY_UNITS = frozenset(
    str(entry["service"]) for entry in LEGACY_V16_MANIFEST_FALLBACKS.values()
)
_LEGACY_FIRST_PARTY_LOG_FILENAMES: dict[str, str] = {
    pid: str(entry["logging"]["filename"])
    for pid, entry in LEGACY_V16_MANIFEST_FALLBACKS.items()
    if entry.get("logging", {}).get("persistent") and entry.get("logging", {}).get("filename")
}

EXTERNAL_SERVICE_UNIT_RE = re.compile(r"^xmhub-[a-z0-9][a-z0-9-]{2,39}\.service$")
DEPENDENCY_DIAGNOSTIC_UNITS: dict[str, str] = {
    "nginx": "nginx.service",
    "docker": "docker.service",
    "crond": "crond.service",
}
BOOT_RESTORE_SYSLOG_TAG = "xiaomi-plugin-hub-restore"
BOOT_RESTORE_SYSLOG_TARGET = f"syslog:{BOOT_RESTORE_SYSLOG_TAG}"
_SOURCE_ID_RE = re.compile(r"^[0-9a-f]{64}$")

REVIEW_NOTICE = (
    "本诊断快照仅按允许字段白名单采集宿主机概要、环境预检、Hub 版本与更新状态、软件源公开元信息、近期任务摘要、"
    "受管与依赖服务 systemd 状态、Unix Socket 及只读 /healthz 探活（日志默认关闭；仅在您主动勾选时采集受管服务"
    "近期日志、本次开机恢复日志及跨重启关键日志，并经双阶段过滤与强脱敏）。严禁采集凭据、Token、Cookie、私钥、完整环境变量、"
    "软件源 PEM 公钥正文、开发者模式批准码、原始配置文件及 /nas/pool0 用户业务文件。"
    "文件仅本地保存且不会自动上传；公开分享或发送给他人协助排查前，请先预览并自行复核内容"
    "（弹窗预览与复制按 512 KiB 动态分配日志空间，下载版在勾选日志后默认保留完整脱敏日志）。"
)

_DROP_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"""["'](?:{SECRET_FIELD_PATTERN})["']\s*:""", re.IGNORECASE), "structured_secret"),
    (re.compile(r"-----BEGIN\s+[A-Z0-9 ]*(?:PRIVATE|EC|RSA|OPENSSH|ENCRYPTED|CERTIFICATE)", re.IGNORECASE), "pem_block"),
    (re.compile(r"(?:^|[\s,{;])(?:cookie|set-cookie|authorization)\s*:", re.IGNORECASE), "raw_auth_header"),
    (re.compile(r"\bXMHUB-PAIR-V\d+:[A-Za-z0-9_-]{8,}", re.IGNORECASE), "pairing_bundle"),
    (
        re.compile(
            r"\bX-[A-Za-z0-9-]+-Session\b"
            r"|\bX-Xiaomi-(?:LAN-)?Proxy-Token\b"
            r"|\bX-CSRF-Token\b",
            re.IGNORECASE,
        ),
        "internal_session_header",
    ),
    (re.compile(r"\bxiaomi_[a-z0-9_]*_session\s*=", re.IGNORECASE), "session_cookie"),
    (re.compile(r"\brtsps?://", re.IGNORECASE), "camera_source"),
    (
        re.compile(
            r"\b(?:ADMIN_TOKEN|SESSION_SECRET|GATEWAY_PROXY_TOKEN|REFRESH_TOKEN|ACCESS_TOKEN|"
            r"PRIVATE_KEY|PASSWORD|PASSWD)\s*=",
            re.IGNORECASE,
        ),
        "env_secret",
    ),
)

_URL_CREDS_RE = re.compile(r"\b(https?|ftps?|socks5h?)://[^/\s@]+@", re.IGNORECASE)
_AUTH_SCHEME_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{4,}", re.IGNORECASE)
_POOL_PATH_RE = re.compile(r"(/nas/pool\d+)/[^\r\n]*")
_TOKEN_PREFIX_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-(?:proj-)?[A-Za-z0-9_-]{20,})\b")


def sanitize_log_message(raw: Any, *, max_chars: int | None = MAX_LOG_MESSAGE_CHARS) -> tuple[str | None, str | None]:
    """Sanitize a journald log line or drop it completely if unsafe secrets/headers are suspected."""
    if not isinstance(raw, str):
        return None, "non_string"
    # Drop the whole record: clipping input before redaction can retain a credential fragment.
    if len(raw) > 1024 * 1024:
        return None, "record_too_large"
    if not raw.strip():
        return None, "empty"

    ctrl_count = sum(1 for ch in raw if (ord(ch) < 32 and ch not in "\r\n\t") or ord(ch) == 127)
    if ctrl_count > 4 or (ctrl_count / max(1, len(raw))) > 0.10:
        return None, "binary_or_control_heavy"

    for pat, reason in _DROP_PATTERNS:
        if pat.search(raw):
            return None, reason

    cleaned = raw.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = "".join(ch for ch in cleaned if ord(ch) >= 32 and ord(ch) != 127)
    cleaned = _URL_CREDS_RE.sub(r"\1://[REDACTED]@", cleaned)
    cleaned = redact_url_queries(cleaned)
    cleaned = _AUTH_SCHEME_RE.sub(r"\1 [REDACTED]", cleaned)
    cleaned = redact_secret_fields(cleaned)
    cleaned = _POOL_PATH_RE.sub(r"\1/[REDACTED_USER_PATH]", cleaned)
    cleaned = _TOKEN_PREFIX_RE.sub("[REDACTED_TOKEN]", cleaned)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return None, "empty"

    # Second pass fail-closed check after normalization
    for pat, reason in _DROP_PATTERNS:
        if pat.search(cleaned):
            return None, reason

    if max_chars is not None and len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1] + "…"
    return cleaned, None


def sanitize_diagnostic_text(raw: Any, *, max_chars: int = 200) -> str | None:
    """Sanitize free-form diagnostic messages from state files or /healthz payloads."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        text = str(raw)
    else:
        text = raw
    if not text.strip():
        return None
    cleaned, drop_reason = sanitize_log_message(text)
    if cleaned is None:
        return None if drop_reason in ("empty", "non_string") else "[REDACTED]"
    if max_chars > 1 and len(cleaned) > max_chars:
        return cleaned[: max_chars - 1] + "…"
    return cleaned


def build_diagnostics_filename(generated_at: str | None = None, plugin_id: str | None = None) -> str:
    if plugin_id is not None and not PLUGIN_ID_RE.fullmatch(plugin_id):
        raise ValueError("无效的插件 ID")
    prefix = f"xmhub-{plugin_id}-diagnostics" if plugin_id else "xiaomi-nas-plugin-hub-diagnostics"
    if generated_at:
        compact = "".join(ch for ch in generated_at if ch.isalnum() or ch in ("T", "Z"))
        if len(compact) >= 16:
            return f"{prefix}-{compact[:16]}.json"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}-{stamp}.json"


def _utf8_json_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")) + 1


def _indented_entry_bytes(item: dict[str, Any], indent_spaces: int = 6) -> int:
    pad = " " * indent_spaces
    rendered = "\n".join(pad + ln for ln in json.dumps(item, ensure_ascii=False, indent=2).splitlines()) + ",\n"
    return len(rendered.encode("utf-8"))


def _waterfill_groups_by_bytes(
    items: list[dict[str, Any]],
    group_key: str,
    budget_bytes: int,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Allocate `budget_bytes` across active groups via max-min fair water-filling, retaining newest entries."""
    if not items:
        return [], 0, False
    if budget_bytes <= 0:
        return [], 0, True

    group_order: list[str] = []
    groups: dict[str, list[tuple[int, dict[str, Any], int]]] = {}
    total_demand = 0
    for idx, item in enumerate(items):
        grp_val = str(item.get(group_key) or "")
        cost = _indented_entry_bytes(item)
        total_demand += cost
        if grp_val not in groups:
            groups[grp_val] = []
            group_order.append(grp_val)
        groups[grp_val].append((idx, item, cost))

    if total_demand <= budget_bytes:
        return list(items), total_demand, False

    demands = {g: sum(entry[2] for entry in groups[g]) for g in group_order}
    sorted_groups = sorted(demands.items(), key=lambda kv: kv[1])
    quota: dict[str, int] = {}
    remaining = budget_bytes
    for pos, (grp_val, demand_g) in enumerate(sorted_groups):
        left_count = len(sorted_groups) - pos
        fair_share = remaining // left_count
        if demand_g <= fair_share:
            quota[grp_val] = demand_g
            remaining -= demand_g
        else:
            extra = remaining % left_count
            for rem_pos in range(pos, len(sorted_groups)):
                rem_grp = sorted_groups[rem_pos][0]
                quota[rem_grp] = fair_share + (1 if (rem_pos - pos) < extra else 0)
            remaining = 0
            break

    kept_start: dict[str, int] = {}
    used_by_group: dict[str, int] = {}
    for grp_val in group_order:
        grp_entries = groups[grp_val]
        grp_quota = quota.get(grp_val, 0)
        used = 0
        start_idx = len(grp_entries)
        for cur_idx in range(len(grp_entries) - 1, -1, -1):
            cost = grp_entries[cur_idx][2]
            if used + cost <= grp_quota:
                used += cost
                start_idx = cur_idx
            else:
                break
        kept_start[grp_val] = start_idx
        used_by_group[grp_val] = used

    total_used = sum(used_by_group.values())
    leftover = budget_bytes - total_used
    while leftover > 0:
        candidates: list[tuple[int, str, int]] = []
        for grp_val in group_order:
            start_idx = kept_start[grp_val]
            if start_idx > 0:
                next_cost = groups[grp_val][start_idx - 1][2]
                if next_cost <= leftover:
                    candidates.append((used_by_group[grp_val], grp_val, next_cost))
        if not candidates:
            break
        candidates.sort(key=lambda cand: cand[0])
        _, chosen_grp, chosen_cost = candidates[0]
        kept_start[chosen_grp] -= 1
        used_by_group[chosen_grp] += chosen_cost
        total_used += chosen_cost
        leftover -= chosen_cost

    kept_indexed: list[tuple[int, dict[str, Any]]] = []
    for grp_val in group_order:
        for idx, item, _cost in groups[grp_val][kept_start[grp_val] :]:
            kept_indexed.append((idx, item))
    kept_indexed.sort(key=lambda pair: pair[0])
    kept_items = [item for _idx, item in kept_indexed]
    trimmed = len(kept_items) < len(items)
    return kept_items, total_used, trimmed


def _drop_oldest_from_largest_byte_group(items: list[dict[str, Any]], group_key: str) -> None:
    byte_totals: dict[str, int] = {}
    for item in items:
        grp_val = str(item.get(group_key) or "")
        byte_totals[grp_val] = byte_totals.get(grp_val, 0) + _indented_entry_bytes(item)
    if not byte_totals:
        items.pop(0)
        return
    target_grp = max(byte_totals.items(), key=lambda kv: kv[1])[0]
    for idx, item in enumerate(items):
        if str(item.get(group_key) or "") == target_grp:
            items.pop(idx)
            return
    items.pop(0)


def _enforce_size_budget(
    report: dict[str, Any],
    *,
    max_bytes: int | None = None,
    full_logs: bool = False,
) -> None:
    eff_max_bytes = MAX_DIAGNOSTICS_BYTES if max_bytes is None else max(0, int(max_bytes))
    trunc_reasons: list[str] = report["truncationReasons"]
    logs_obj = report.get("logs") if isinstance(report.get("logs"), dict) else None
    entries = list(logs_obj.get("entries")) if logs_obj and isinstance(logs_obj.get("entries"), list) else []
    persistent_entries = (
        list(logs_obj.get("persistentEntries"))
        if logs_obj and isinstance(logs_obj.get("persistentEntries"), list)
        else []
    )

    if _utf8_json_bytes(report) > eff_max_bytes and logs_obj is not None and (entries or persistent_entries):
        log_trim_reason = "full_log_budget_16mib_trimmed" if full_logs else "log_budget_dynamic_trimmed"
        if log_trim_reason not in trunc_reasons:
            trunc_reasons.append(log_trim_reason)
        report["truncated"] = True

        logs_obj["entries"] = []
        logs_obj["persistentEntries"] = []
        base_non_log_bytes = _utf8_json_bytes(report)
        log_budget = max(0, eff_max_bytes - base_non_log_bytes)

        array_framing_bytes = 8
        j_raw_demand = sum(_indented_entry_bytes(it) for it in entries)
        p_raw_demand = sum(_indented_entry_bytes(it) for it in persistent_entries)
        j_total_demand = (j_raw_demand + array_framing_bytes) if entries else 0
        p_total_demand = (p_raw_demand + array_framing_bytes) if persistent_entries else 0

        if j_total_demand + p_total_demand <= log_budget:
            kept_j = entries
            kept_p = persistent_entries
        else:
            j_base = int(log_budget * JOURNAL_LOG_BASE_RATIO)
            p_base = log_budget - j_base
            if j_total_demand <= j_base:
                j_alloc = j_total_demand
                p_alloc = log_budget - j_alloc
            elif p_total_demand <= p_base:
                p_alloc = p_total_demand
                j_alloc = log_budget - p_alloc
            else:
                j_alloc = j_base
                p_alloc = p_base

            kept_j, used_j, trimmed_j = _waterfill_groups_by_bytes(
                entries, "unit", max(0, j_alloc - array_framing_bytes)
            )
            kept_p, used_p, trimmed_p = _waterfill_groups_by_bytes(
                persistent_entries, "service", max(0, p_alloc - array_framing_bytes)
            )

            actual_j = (used_j + array_framing_bytes) if kept_j else 0
            actual_p = (used_p + array_framing_bytes) if kept_p else 0
            if trimmed_p and actual_j + actual_p < log_budget:
                kept_p, used_p, trimmed_p = _waterfill_groups_by_bytes(
                    persistent_entries,
                    "service",
                    max(0, log_budget - actual_j - array_framing_bytes),
                )
                actual_p = (used_p + array_framing_bytes) if kept_p else 0
            if trimmed_j and actual_j + actual_p < log_budget:
                kept_j, used_j, trimmed_j = _waterfill_groups_by_bytes(
                    entries,
                    "unit",
                    max(0, log_budget - actual_p - array_framing_bytes),
                )

        logs_obj["entries"] = kept_j
        logs_obj["persistentEntries"] = kept_p
        entries = kept_j
        persistent_entries = kept_p

        while _utf8_json_bytes(report) > eff_max_bytes and (entries or persistent_entries):
            j_bytes_now = sum(_indented_entry_bytes(it) for it in entries)
            p_bytes_now = sum(_indented_entry_bytes(it) for it in persistent_entries)
            if entries and (not persistent_entries or j_bytes_now * (1.0 - JOURNAL_LOG_BASE_RATIO) >= p_bytes_now * JOURNAL_LOG_BASE_RATIO):
                _drop_oldest_from_largest_byte_group(entries, "unit")
            else:
                _drop_oldest_from_largest_byte_group(persistent_entries, "service")

    hub_obj = report.get("hub") if isinstance(report.get("hub"), dict) else None
    if _utf8_json_bytes(report) > eff_max_bytes and hub_obj is not None:
        recent_ops = hub_obj.get("recentOperations")
        if isinstance(recent_ops, list) and recent_ops:
            while _utf8_json_bytes(report) > eff_max_bytes and recent_ops:
                recent_ops.pop()
            if "global_budget_trimmed_details" not in trunc_reasons:
                trunc_reasons.append("global_budget_trimmed_details")
        auto_obj = hub_obj.get("autoUpdate") if isinstance(hub_obj.get("autoUpdate"), dict) else None
        if _utf8_json_bytes(report) > eff_max_bytes and auto_obj is not None:
            for field in ("recentHistory", "pausedTargets"):
                arr = auto_obj.get(field)
                if isinstance(arr, list) and arr:
                    arr.clear()
                    if "global_budget_trimmed_details" not in trunc_reasons:
                        trunc_reasons.append("global_budget_trimmed_details")

    preflight_obj = report.get("preflight") if isinstance(report.get("preflight"), dict) else None
    if _utf8_json_bytes(report) > eff_max_bytes and preflight_obj and isinstance(preflight_obj.get("checks"), list):
        for chk in preflight_obj["checks"]:
            if isinstance(chk, dict) and isinstance(chk.get("summary"), str) and len(chk["summary"]) > 80:
                chk["summary"] = chk["summary"][:79] + "…"
        if "global_budget_trimmed_details" not in trunc_reasons:
            trunc_reasons.append("global_budget_trimmed_details")
        if _utf8_json_bytes(report) > eff_max_bytes:
            preflight_obj["checks"] = []

    plugins_obj = report.get("plugins") if isinstance(report.get("plugins"), dict) else None
    if _utf8_json_bytes(report) > eff_max_bytes and plugins_obj and isinstance(plugins_obj.get("packages"), list):
        plugins_obj["packages"] = [
            {
                "id": p.get("id"),
                "status": p.get("status"),
                "serviceStatus": (
                    {
                        "unit": p["serviceStatus"].get("unit"),
                        "activeState": p["serviceStatus"].get("activeState"),
                    }
                    if isinstance(p.get("serviceStatus"), dict)
                    else None
                ),
            }
            for p in plugins_obj["packages"]
            if isinstance(p, dict)
        ]
        if "global_budget_trimmed_plugins" not in trunc_reasons:
            trunc_reasons.append("global_budget_trimmed_plugins")
        if _utf8_json_bytes(report) > eff_max_bytes:
            plugins_obj["packages"] = []

    if _utf8_json_bytes(report) > eff_max_bytes and hub_obj is not None:
        for field in ("marketSources", "nativeProjectionKeys"):
            arr = hub_obj.get(field)
            if isinstance(arr, list) and arr:
                arr.clear()
                if "global_budget_trimmed_details" not in trunc_reasons:
                    trunc_reasons.append("global_budget_trimmed_details")
            if _utf8_json_bytes(report) <= eff_max_bytes:
                break
    if trunc_reasons:
        report["truncated"] = True
    if _utf8_json_bytes(report) > eff_max_bytes:
        raise SecurityBoundaryError("DIAGNOSTICS_BUDGET_EXCEEDED", "诊断摘要超过导出上限，请缩小导出范围", int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE))
