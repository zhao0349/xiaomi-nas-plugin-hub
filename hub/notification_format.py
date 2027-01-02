"""Pure notification payload text/data-format validation, normalization, and public-view serialization."""

from __future__ import annotations

import copy
import math
import re
from typing import Any
from urllib.parse import unquote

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


class NotificationValidationError(ValueError):
    """Raised when incoming notification payload fails schema or safety checks."""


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
    default_lease_ms: int = 90_000,
    min_lease_ms: int = 15_000,
    max_lease_ms: int = 600_000,
) -> int | None:
    if status not in ACTIVE_NOTIFICATION_STATUSES:
        return None
    if not has_key or raw_lease is None:
        return None if allow_unleased else default_lease_ms
    if isinstance(raw_lease, bool) or not isinstance(raw_lease, (int, float)) or not math.isfinite(raw_lease):
        raise NotificationValidationError("leaseMs 必须为有限数字")
    return max(min_lease_ms, min(max_lease_ms, int(raw_lease)))


def _parse_notification_fields(
    raw: dict[str, Any],
    *,
    allow_unleased: bool | None = None,
    strict_progress: bool = True,
    default_lease_ms: int = 90_000,
    min_lease_ms: int = 15_000,
    max_lease_ms: int = 600_000,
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
        default_lease_ms=default_lease_ms,
        min_lease_ms=min_lease_ms,
        max_lease_ms=max_lease_ms,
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
