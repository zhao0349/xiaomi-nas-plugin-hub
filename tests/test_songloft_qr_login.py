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
                ("waiting", marker, "等待扫码"),
                ("scanned", marker, "已扫码"),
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

    def test_miot_qr_protocol(self):
        subprocess.run([fixture._find_node(), str(Path(__file__).with_suffix(".cjs"))], check=True)
