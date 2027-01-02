"""Unit regression tests for pure notification display helpers in hub/notification_format.py."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

from hub import notification_format, notifications
from hub.notification_format import (
    DEFAULT_HUB_OWNER_LABEL,
    DEFAULT_OPERATION_TITLE,
    INSTALL_STAGE_TEXT,
    build_notification_public_view,
    format_default_owner_label,
    format_hub_operation_display_text,
    notification_sort_key,
)


class NotificationFormatDisplayTests(unittest.TestCase):
    def test_format_default_owner_label_maps_hub_and_preserves_plugin_id(self) -> None:
        self.assertEqual(format_default_owner_label("hub"), DEFAULT_HUB_OWNER_LABEL)
        self.assertEqual(format_default_owner_label("nvr"), "nvr")
        self.assertEqual(format_default_owner_label("dockerctl"), "dockerctl")

    def test_format_hub_operation_display_text_for_install_and_generic_ops(self) -> None:
        install_display = format_hub_operation_display_text(
            kind="plugin_install",
            target="nvr",
            title="安装 NVR",
            raw_stage="downloading",
            raw_detail="downloading",
        )
        self.assertEqual(
            install_display,
            {
                "ownerLabel": DEFAULT_HUB_OWNER_LABEL,
                "title": "安装 NVR",
                "stage": INSTALL_STAGE_TEXT["downloading"],
                "detail": "",
                "testId": "hub-operation-card-nvr",
            },
        )

        install_with_detail = format_hub_operation_display_text(
            kind="plugin_install",
            target="nvr",
            title="",
            raw_stage="installing",
            raw_detail="解压插件包中",
        )
        self.assertEqual(install_with_detail["title"], "nvr")
        self.assertEqual(install_with_detail["stage"], INSTALL_STAGE_TEXT["installing"])
        self.assertEqual(install_with_detail["detail"], "解压插件包中")

        generic_fallback = format_hub_operation_display_text(
            kind="",
            target="",
            title=None,
            raw_stage="queued",
            raw_detail="queued",
        )
        self.assertEqual(generic_fallback["title"], DEFAULT_OPERATION_TITLE)
        self.assertEqual(generic_fallback["stage"], "queued")
        self.assertEqual(generic_fallback["detail"], "queued")
        self.assertEqual(generic_fallback["testId"], "hub-operation-card-")

    def test_build_notification_public_view_coerces_defaults_and_deep_copies_link_action(self) -> None:
        src = {
            "id": "nvr:export:1",
            "ownerPluginId": "nvr",
            "ownerLabel": "摄像头录像",
            "title": "导出完成",
            "status": "succeeded",
            "stage": None,
            "progressMode": None,
            "percent": 100.0,
            "detail": None,
            "error": None,
            "actionKind": None,
            "actionTarget": None,
            "linkAction": {"label": "下载", "href": "/apps/nvr/clip.mp4"},
            "testId": None,
            "leaseMs": None,
            "createdAtMs": 1000,
            "updatedAtMs": 2000,
            "finishedAtMs": 2000,
            "dismissed": False,
            "lastHeartbeatAtMs": 2000,
        }
        view = build_notification_public_view(src)
        self.assertEqual(view["stage"], "")
        self.assertEqual(view["progressMode"], "indeterminate")
        self.assertEqual(view["detail"], "")
        self.assertNotIn("dismissed", view)
        self.assertNotIn("lastHeartbeatAtMs", view)

        view["linkAction"]["label"] = "mutated"
        self.assertEqual(src["linkAction"]["label"], "下载")

        no_link = build_notification_public_view({**src, "linkAction": None})
        self.assertIsNone(no_link["linkAction"])

    def test_notification_sort_key_orders_active_first_then_newest(self) -> None:
        records = [
            {"id": "done-new", "status": "succeeded", "updatedAtMs": 5000, "createdAtMs": 4000},
            {"id": "active-old", "status": "running", "updatedAtMs": 1000, "createdAtMs": 900},
            {"id": "active-new", "status": "queued", "updatedAtMs": 2000, "createdAtMs": 1500},
            {"id": "notice-old", "status": "notice", "updatedAtMs": 5000, "createdAtMs": 3000},
        ]
        ordered_ids = [r["id"] for r in sorted(records, key=notification_sort_key)]
        self.assertEqual(ordered_ids, ["active-new", "active-old", "done-new", "notice-old"])

        custom_ordered = [
            r["id"]
            for r in sorted(
                records,
                key=lambda rec: notification_sort_key(rec, active_statuses={"notice"}),
            )
        ]
        self.assertEqual(custom_ordered[0], "notice-old")

    def test_display_boundary_is_stdlib_only_and_keeps_non_display_in_notifications(self) -> None:
        mod_path = Path(notification_format.__file__)
        tree = ast.parse(mod_path.read_text(encoding="utf-8"))
        imported_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "hub/notification_format.py must not have relative imports")
                if node.module:
                    imported_modules.add(node.module.split(".")[0])
        self.assertEqual(imported_modules, {"__future__", "collections", "copy", "typing"})

        # Non-display validation/security/lease duties must remain in hub/notifications.py, not here.
        for non_display in (
            "NotificationValidationError",
            "_require_clean_str",
            "_validate_safe_same_origin_href",
            "_validate_link_action",
            "_normalize_lease_ms",
            "_parse_notification_fields",
            "ACTIVE_NOTIFICATION_STATUSES",
            "VALID_NOTIFICATION_STATUSES",
        ):
            self.assertFalse(
                hasattr(notification_format, non_display),
                f"hub.notification_format should not own non-display symbol {non_display}",
            )
            self.assertTrue(
                hasattr(notifications, non_display),
                f"hub.notifications should retain non-display symbol {non_display}",
            )


if __name__ == "__main__":
    unittest.main()
