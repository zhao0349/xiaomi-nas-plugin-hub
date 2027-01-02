"""Pure notification display text, sorting, and public-view presentation helpers."""

from __future__ import annotations

import copy
from collections.abc import Collection
from typing import Any

DEFAULT_HUB_OWNER_LABEL = "插件中心"
DEFAULT_OPERATION_TITLE = "后台任务"
INSTALL_STAGE_TEXT: dict[str, str] = {
    "queued": "正在准备",
    "downloading": "正在下载",
    "installing": "正在安装",
}
_DEFAULT_ACTIVE_STATUSES = frozenset({"queued", "running"})


def format_default_owner_label(owner_id: str) -> str:
    """Return the default display label for a notification owner."""
    return DEFAULT_HUB_OWNER_LABEL if owner_id == "hub" else owner_id


def format_hub_operation_display_text(
    *,
    kind: str,
    target: str,
    title: Any,
    raw_stage: Any,
    raw_detail: Any,
) -> dict[str, str]:
    """Format display-only text fields for a Hub operation notification."""
    stage_str = str(raw_stage or "")
    detail_str = str(raw_detail or "")
    if kind == "plugin_install":
        stage = INSTALL_STAGE_TEXT.get(stage_str, stage_str)
        detail = "" if detail_str in INSTALL_STAGE_TEXT else detail_str
    else:
        stage = stage_str
        detail = detail_str
    return {
        "ownerLabel": DEFAULT_HUB_OWNER_LABEL,
        "title": str(title or target or kind or DEFAULT_OPERATION_TITLE),
        "stage": stage,
        "detail": detail,
        "testId": f"hub-operation-card-{target or kind}",
    }


def build_notification_public_view(rec: dict[str, Any]) -> dict[str, Any]:
    """Build a detached public-facing notification view dictionary."""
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


def notification_sort_key(
    rec: dict[str, Any],
    *,
    active_statuses: Collection[str] = _DEFAULT_ACTIVE_STATUSES,
) -> tuple[int, int, int]:
    """Sort active notifications first, then newest updatedAtMs and createdAtMs."""
    is_active = rec["status"] in active_statuses
    return (0 if is_active else 1, -int(rec["updatedAtMs"]), -int(rec["createdAtMs"]))
