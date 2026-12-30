"""Songloft's owner API and MIoT QR flow, using synthetic responses only."""
from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests import test_songloft_local_queue as fixture


class SongloftQrLoginTest(unittest.TestCase):
    def setUp(self):
        self.api = fixture.Songloft(fixture._FakeEngine(), fixture._FakeSandbox())
        self.app = fixture.songloft_app.create_application(self.api)

    def post(self, action, **data):
        return fixture._wsgi_call(self.app, "POST", "/api/auth/" + action, body=data)

    def test_only_a_displayable_challenge_or_trusted_link_can_start_a_flow(self):
        image = "data:image/png;base64,iVBORw0KGgpmaXh0dXJl"
        link = "https://account.xiaomi.com/authorize?flow=fixture"
        for qr, url, expected in (
            (image, "https://other.invalid/", (image, "")),
            ("data:image/png;base64,PGh0bWw+", link, ("", link)),
            ("", "", None),
            ("https://account.xiaomi.com/not-an-image", "https://account.xiaomi.com.other.invalid/", None),
            ("data:image/png;base64,***", "https://other.invalid@account.xiaomi.com/", None),
            ("", "https://account.xiaomi.com:8080/authorize", None),
            ("", "https://account.xiaomi.com/\n", None),
        ):
            with self.subTest(qr=qr, url=url):
                self.api.call = Mock(side_effect=lambda _, *, method, data: {
                    "success": True, "account_id": data["account_id"], "qrcode_url": qr, "login_url": url,
                })
                status, result = self.post("qrcode", accountId="untrusted")
                if not expected:
                    self.assertEqual((status, result["errorCode"]), (502, "QR_INIT"))
                    continue
                self.assertEqual((status, result["qrUrl"], result["loginUrl"]), (200, *expected))
                self.assertNotEqual(result["accountId"], "untrusted")
                self.assertEqual(self.post("cancel", accountId=result["accountId"])[0], 200)
                self.api.call.assert_called_with("/jsplugin/miot/auth/qrcode/cancel", method="POST",
                                                 data={"account_id": result["accountId"]})

    def test_no_upstream_text_or_grant_in_poll_response_or_diagnostics(self):
        marker = "private-fixture"
        with patch.object(fixture.songloft_app, "_songloft_log") as log:
            for state, reason, expected in (
                ("waiting", marker, "等待授权中"),
                ("scanned", marker, "等待授权中"),
                ("waiting", "QR_RETRY", "正在重试"),
                ("scanned", "QR_CONFIRMING", "正在获取音箱服务授权"),
                ("expired", "QR_TIMEOUT", "超时"),
                ("expired", "QR_EXPIRED", "过期"),
                ("error", "QR_CHALLENGE", "安全验证"),
                ("error", "QR_HTTP_403", "403"),
                ("error", marker, "无效"),
                ("unexpected", marker, "无效"),
                ("success", marker, "无效"),  # missing actual account id
            ):
                with self.subTest(state=state, reason=reason):
                    self.api.call = Mock(return_value={"success": True, "state": state, "message": reason,
                                                       "passToken": marker})
                    status, result = self.post("poll", accountId=marker)
                    self.assertEqual(status, 200)
                    self.assertIn(expected, result["message"])
                    self.assertNotIn(marker, json.dumps(result))
                    self.assertNotIn(marker, str(log.call_args_list))
            self.api.call = Mock(return_value={"success": True, "state": "success",
                                               "account_id": "123", "message": marker})
            self.assertEqual(self.post("poll", accountId=marker)[1],
                             {"ok": True, "state": "success", "message": "小米账号已绑定。"})

    def test_poll_after_cancel_is_not_reported_as_failed_authorization(self):
        active_flows = set()

        def engine_response(path, *, method, data):
            flow = data["account_id"]
            if path.endswith("/qrcode"):
                active_flows.add(flow)
                return {"success": True, "account_id": flow,
                        "qrcode_url": "data:image/png;base64,iVBORw0KGgpmaXh0dXJl"}
            if path.endswith("/cancel"):
                active_flows.discard(flow)
                return {"success": True}
            if path.endswith("/poll"):
                reason = "QR_HTTP_403" if flow in active_flows else "QR_GONE"
                return {"success": True, "state": "failed", "message": reason}
            self.fail("unexpected engine request")

        self.api.call = engine_response
        with patch.object(fixture.songloft_app, "_songloft_log") as log:
            flow = self.post("qrcode")[1]["accountId"]
            self.assertEqual(self.post("cancel", accountId=flow)[0], 200)
            status, result = self.post("poll", accountId=flow)
            self.assertEqual((status, result["state"], result["errorCode"]), (200, "error", "QR_GONE"))
            log.assert_not_called()

            # Real rejection while a flow is still active must remain visible.
            flow = self.post("qrcode")[1]["accountId"]
            status, result = self.post("poll", accountId=flow)
            self.assertEqual((status, result["state"], result["errorCode"]), (200, "error", "QR_HTTP_403"))
            log.assert_called_once()
            self.assertEqual(log.call_args.args[1], "songloft_qr_failed")

    def test_miot_qr_protocol(self):
        subprocess.run([fixture._find_node(), str(Path(__file__).with_suffix(".cjs"))], check=True)
