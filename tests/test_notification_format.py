"""Unit regression tests for the pure notification text/data-format module hub/notification_format.py."""

from __future__ import annotations

import ast
import math
import unittest
from pathlib import Path

from hub import notification_format, notifications
from hub.notification_format import (
    NotificationValidationError,
    _normalize_lease_ms,
    _parse_notification_fields,
    _record_sort_key,
    _require_clean_str,
    _validate_link_action,
    _validate_safe_same_origin_href,
    build_notification_public_view,
)


class NotificationFormatTests(unittest.TestCase):
    def test_require_clean_str_trims_truncates_and_validates(self) -> None:
        self.assertEqual(_require_clean_str(None, "title", default="fallback"), "fallback")
        self.assertEqual(_require_clean_str("  hello  ", "title", required=True), "hello")
        self.assertEqual(_require_clean_str("abcdef", "title", max_len=4), "abcd")

        with self.assertRaises(NotificationValidationError):
            _require_clean_str(None, "title", required=True)
        with self.assertRaises(NotificationValidationError):
            _require_clean_str("   ", "title", required=True)
        with self.assertRaises(NotificationValidationError):
            _require_clean_str(123, "title")

    def test_validate_safe_same_origin_href_accepts_relative_and_rejects_unsafe(self) -> None:
        self.assertEqual(
            _validate_safe_same_origin_href("  /apps/nvr/media/1/file?download=1#top "),
            "/apps/nvr/media/1/file?download=1#top",
        )
        for bad in (
            123,
            "",
            "   ",
            "/" + "a" * 512,
            "https://example.com/a",
            "//example.com/a",
            "/apps/../etc/passwd",
            "/apps/%2e%2e/etc/passwd",
            "/apps/foo%5cbar",
            "/apps/foo\nbar",
            '/apps/foo"bar',
            "/apps/<script>",
        ):
            with self.subTest(bad=bad), self.assertRaises(NotificationValidationError):
                _validate_safe_same_origin_href(bad)

    def test_validate_link_action_enforces_schema_and_download_filename(self) -> None:
        self.assertIsNone(_validate_link_action(None))
        self.assertEqual(
            _validate_link_action({"label": "下载", "href": "/api/export/1", "download": "report.json"}),
            {"label": "下载", "href": "/api/export/1", "download": "report.json"},
        )
        self.assertEqual(
            _validate_link_action({"label": "查看", "href": "/api/export/1", "download": "   "}),
            {"label": "查看", "href": "/api/export/1"},
        )
        for bad in (
            "not-a-dict",
            {"label": "下载", "href": "/ok", "extra": "nope"},
            {"label": "下载", "href": "/ok", "download": "a/b.txt"},
            {"label": "下载", "href": "/ok", "download": "a\\b.txt"},
            {"label": "下载", "href": "/ok", "download": "bad\x00name"},
        ):
            with self.subTest(bad=bad), self.assertRaises(NotificationValidationError):
                _validate_link_action(bad)

    def test_normalize_lease_ms_clamps_active_and_clears_inactive(self) -> None:
        self.assertIsNone(
            _normalize_lease_ms(30_000, has_key=True, status="succeeded", allow_unleased=False)
        )
        self.assertIsNone(
            _normalize_lease_ms(None, has_key=False, status="running", allow_unleased=True)
        )
        self.assertEqual(
            _normalize_lease_ms(None, has_key=False, status="running", allow_unleased=False),
            90_000,
        )
        self.assertEqual(
            _normalize_lease_ms(1_000, has_key=True, status="queued", allow_unleased=False),
            15_000,
        )
        self.assertEqual(
            _normalize_lease_ms(9_999_999, has_key=True, status="running", allow_unleased=False),
            600_000,
        )
        for bad in (True, "30000", math.nan, math.inf):
            with self.subTest(bad=bad), self.assertRaises(NotificationValidationError):
                _normalize_lease_ms(bad, has_key=True, status="running", allow_unleased=False)

    def test_parse_notification_fields_progress_actions_and_stateless_notice(self) -> None:
        parsed_active = _parse_notification_fields(
            {
                "id": "hub:dl:1",
                "ownerPluginId": "hub",
                "title": "下载固件",
                "status": "running",
                "percent": 150.25,
                "actionKind": "hub_cancel_download",
                "actionTarget": "dl-1",
                "testId": "smoke:1",
            }
        )
        self.assertEqual(parsed_active["ownerLabel"], "插件中心")
        self.assertEqual(parsed_active["progressMode"], "determinate")
        self.assertEqual(parsed_active["percent"], 100.0)
        self.assertEqual(parsed_active["actionKind"], "hub_cancel_download")
        self.assertEqual(parsed_active["actionTarget"], "dl-1")
        self.assertEqual(parsed_active["testId"], "smoke:1")
        self.assertIsNone(parsed_active["leaseMs"])

        # Notice status forces indeterminate mode with no percent or lease.
        parsed_notice = _parse_notification_fields(
            {
                "id": "nvr:notice:1",
                "ownerPluginId": "nvr",
                "title": "录像提醒",
                "status": "notice",
                "progressMode": "determinate",
                "percent": 50,
                "leaseMs": 30_000,
            }
        )
        self.assertEqual(parsed_notice["ownerLabel"], "nvr")
        self.assertEqual(parsed_notice["progressMode"], "indeterminate")
        self.assertIsNone(parsed_notice["percent"])
        self.assertIsNone(parsed_notice["leaseMs"])

        # Recovery action kept on failed/interrupted, stripped on active/succeeded.
        failed = _parse_notification_fields(
            {
                "id": "hub:upd:1",
                "ownerPluginId": "hub",
                "title": "更新失败",
                "status": "failed",
                "actionKind": "hub_open_update_center",
                "actionTarget": "upd-1",
            }
        )
        self.assertEqual(failed["actionKind"], "hub_open_update_center")

        succeeded = _parse_notification_fields(
            {
                "id": "hub:upd:1",
                "ownerPluginId": "hub",
                "title": "更新完成",
                "status": "succeeded",
                "actionKind": "hub_open_update_center",
                "actionTarget": "upd-1",
            }
        )
        self.assertIsNone(succeeded["actionKind"])
        self.assertIsNone(succeeded["actionTarget"])

        # Non-strict reload tolerates malformed percent/progressMode; strict mode rejects.
        relaxed = _parse_notification_fields(
            {
                "id": "nvr:job:2",
                "ownerPluginId": "nvr",
                "title": "历史任务",
                "status": "running",
                "percent": "bad",
                "progressMode": "bogus",
            },
            strict_progress=False,
        )
        self.assertEqual(relaxed["progressMode"], "indeterminate")
        self.assertIsNone(relaxed["percent"])

        with self.assertRaises(NotificationValidationError):
            _parse_notification_fields(
                {
                    "id": "nvr:job:2",
                    "ownerPluginId": "nvr",
                    "title": "任务",
                    "status": "running",
                    "percent": "bad",
                },
                strict_progress=True,
            )

    def test_build_notification_public_view_deep_copies_link_action_and_sort_key_orders_active_first(self) -> None:
        src = {
            "id": "nvr:export:1",
            "ownerPluginId": "nvr",
            "ownerLabel": "摄像头录像",
            "title": "导出完成",
            "status": "succeeded",
            "stage": "done",
            "progressMode": "determinate",
            "percent": 100.0,
            "detail": "",
            "error": None,
            "actionKind": None,
            "actionTarget": None,
            "linkAction": {"label": "下载", "href": "/apps/nvr/clip.mp4"},
            "testId": None,
            "leaseMs": None,
            "createdAtMs": 1000,
            "updatedAtMs": 2000,
            "finishedAtMs": 2000,
        }
        view = build_notification_public_view(src)
        view["linkAction"]["label"] = "mutated"
        self.assertEqual(src["linkAction"]["label"], "下载")

        records = [
            {"id": "done-new", "status": "succeeded", "updatedAtMs": 5000, "createdAtMs": 4000},
            {"id": "active-old", "status": "running", "updatedAtMs": 1000, "createdAtMs": 900},
            {"id": "active-new", "status": "queued", "updatedAtMs": 2000, "createdAtMs": 1500},
            {"id": "notice-old", "status": "notice", "updatedAtMs": 5000, "createdAtMs": 3000},
        ]
        ordered_ids = [r["id"] for r in sorted(records, key=_record_sort_key)]
        self.assertEqual(ordered_ids, ["active-new", "active-old", "done-new", "notice-old"])

    def test_notification_format_is_stdlib_only_and_notifications_has_no_unused_reexports(self) -> None:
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
        self.assertEqual(imported_modules, {"__future__", "copy", "math", "re", "typing", "urllib"})

        # Helpers and constants unused by hub/notifications.py must not be forwarded as a compat layer.
        for internal_only in (
            "_validate_safe_same_origin_href",
            "_validate_link_action",
            "_normalize_lease_ms",
            "VALID_PROGRESS_MODES",
            "ACTIVE_ACTION_KINDS",
            "RECOVERY_ACTION_KINDS",
            "VALID_ACTION_KINDS",
            "_CONTROL_OR_UNSAFE_RE",
        ):
            self.assertFalse(
                hasattr(notifications, internal_only),
                f"hub.notifications should not re-export {internal_only}",
            )


if __name__ == "__main__":
    unittest.main()
