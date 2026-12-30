"""Songloft's owner API, shared xiaomi_auth integration, and MIoT protocol tests."""
from __future__ import annotations

import base64
import json
import subprocess
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from tests import test_songloft_local_queue as fixture

_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


def _mi_json(payload: dict, status: int = 200, headers: dict | None = None):
    raw = ("&&&START&&&" + json.dumps(payload)).encode("utf-8")
    return status, headers or {}, raw


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class SongloftQrLoginTest(unittest.TestCase):
    def setUp(self):
        self.http_calls: list[tuple[str, str, dict, bytes | None]] = []
        self.http_handler = None

        def dispatch(url, *, method="GET", headers=None, data=None, timeout=20.0):
            self.http_calls.append((method, url, dict(headers or {}), data))
            assert self.http_handler is not None, f"unexpected HTTP call: {method} {url}"
            return self.http_handler(url, method=method, headers=headers or {}, data=data)

        self.logger = Mock()
        self.api = fixture.Songloft(
            fixture._FakeEngine(),
            fixture._FakeSandbox(),
            logger=self.logger,
            auth_http_fn=dispatch,
        )
        self.addCleanup(self.api.close)
        self.app = fixture.songloft_app.create_application(self.api)

    def post(self, action, **data):
        return fixture._wsgi_call(self.app, "POST", "/api/auth/" + action, body=data)

    def get(self, action, query=""):
        return fixture._wsgi_call(self.app, "GET", "/api/auth/" + action, query=query)

    def test_qr_start_uses_mijia_without_json_on_login_url_and_validates_challenge(self):
        def handler(url, **_kwargs):
            if "/pass/serviceLogin" in url:
                return _mi_json({"code": 70016, "_sign": "s", "qs": "q", "callback": "https://account.xiaomi.com/cb"})
            if "/longPolling/loginUrl" in url:
                qs = parse_qs(urlsplit(url).query)
                self.assertEqual(qs.get("sid"), ["mijia"])
                self.assertNotIn("_json", qs)
                return _mi_json({
                    "code": 0,
                    "qr": "https://account.xiaomi.com/qr.png",
                    "loginUrl": "https://account.xiaomi.com/authorize?flow=fixture",
                    "lp": "https://account.xiaomi.com/lp",
                    "timeout": 120,
                })
            if url.endswith("/qr.png"):
                return 200, {"Content-Type": "text/html"}, b"<html>bad</html>"
            return _mi_json({"code": 70016})

        self.http_handler = handler
        status, result = self.post("qrcode")
        self.assertEqual(status, 200)
        self.assertEqual(result["qrUrl"], "")
        self.assertEqual(result["loginUrl"], "https://account.xiaomi.com/authorize?flow=fixture")
        self.assertEqual(self.post("cancel", accountId=result["accountId"])[0], 200)

        # Bad image with untrusted link must fail with QR_INIT and leave no live flow.
        def bad_handler(url, **_kwargs):
            if "/pass/serviceLogin" in url:
                return _mi_json({"code": 70016, "_sign": "s", "qs": "q", "callback": "https://account.xiaomi.com/cb"})
            if "/longPolling/loginUrl" in url:
                return _mi_json({
                    "code": 0,
                    "qr": "https://account.xiaomi.com/qr.png",
                    "loginUrl": "https://other.invalid/authorize",
                    "lp": "https://account.xiaomi.com/lp",
                    "timeout": 120,
                })
            return 200, {}, b"not-an-image"

        self.http_handler = bad_handler
        status, result = self.post("qrcode")
        self.assertEqual((status, result["errorCode"]), (502, "QR_INIT"))

    def test_qr_success_hands_off_pass_token_to_miot_auth_token_and_cancel_suppresses_gone_warning(self):
        marker = "secret-pass-token-fixture"
        poll_count = 0

        def handler(url, **_kwargs):
            nonlocal poll_count
            if "/pass/serviceLogin" in url:
                return _mi_json({"code": 70016, "_sign": "s", "qs": "q", "callback": "https://account.xiaomi.com/cb"})
            if "/longPolling/loginUrl" in url:
                return _mi_json({
                    "code": 0,
                    "qr": "https://account.xiaomi.com/qr.png",
                    "loginUrl": "https://account.xiaomi.com/authorize?flow=fixture",
                    "lp": "https://account.xiaomi.com/lp",
                    "timeout": 120,
                })
            if url.endswith("/qr.png"):
                return 200, {"Content-Type": "image/png"}, _PNG_1X1
            poll_count += 1
            return _mi_json({"code": 0, "userId": "123456", "cUserId": "cuid-1", "passToken": marker})

        self.http_handler = handler
        miot_calls = []

        def fake_miot(path, data=None, **_kwargs):
            miot_calls.append((path, data))
            return {"success": True, "state": "success", "account_id": "123456"}

        self.api.miot = fake_miot
        status, started = self.post("qrcode")
        self.assertEqual(status, 200)
        flow = started["accountId"]

        def is_done():
            _, res = self.post("poll", accountId=flow)
            return res["state"] == "success"

        self.assertTrue(_wait_until(is_done))
        self.assertEqual(miot_calls[0][0], "/auth/token")
        self.assertEqual(miot_calls[0][1]["user_id"], "123456")
        self.assertEqual(miot_calls[0][1]["pass_token"], marker)
        self.assertEqual(miot_calls[0][1]["c_user_id"], "cuid-1")
        self.assertTrue(miot_calls[0][1]["device_id"])
        self.assertNotIn(marker, str(self.logger.log.call_args_list))

        with patch.object(fixture.songloft_app, "_songloft_log") as log:
            status, result = self.post("poll", accountId="unknown-flow")
            self.assertEqual((status, result["state"], result["errorCode"]), (200, "error", "QR_GONE"))
            log.assert_not_called()

    def test_qr_active_failure_logs_songloft_qr_failed_without_secrets(self):
        marker = "private-qr-marker"

        def handler(url, **_kwargs):
            if "/pass/serviceLogin" in url:
                return _mi_json({"code": 70016, "_sign": "s", "qs": "q", "callback": "https://account.xiaomi.com/cb"})
            if "/longPolling/loginUrl" in url:
                return _mi_json({
                    "code": 0,
                    "qr": "",
                    "loginUrl": "https://account.xiaomi.com/authorize?flow=" + marker,
                    "lp": "https://account.xiaomi.com/lp",
                    "timeout": 120,
                })
            return 403, {}, b"forbidden " + marker.encode()

        self.http_handler = handler
        flow = self.post("qrcode")[1]["accountId"]
        with patch.object(fixture.songloft_app, "_songloft_log") as log:
            self.assertTrue(_wait_until(lambda: self.post("poll", accountId=flow)[1]["state"] == "error"))
            self.assertTrue(any(call.args[1] == "songloft_qr_failed" for call in log.call_args_list))
            self.assertNotIn(marker, str(log.call_args_list))

    def test_password_captcha_twofa_and_cancel_flow(self):
        pw_secret = "super-secret-password-99"
        pt_secret = "secret-pt-from-2fa"

        def handler(url, **kwargs):
            if "/pass/serviceLogin?" in url:
                self.assertIn("sid=mijia", url)
                return _mi_json({"code": 70016, "_sign": "sig", "qs": "qs", "callback": "https://account.xiaomi.com/cb"})
            if "/pass/serviceLoginAuth2" in url:
                body = (kwargs["data"] or b"").decode("utf-8")
                if "captCode=" not in body:
                    return _mi_json({"code": 87001, "captchaUrl": "/pass/getCode?icodeType=login"})
                return _mi_json({
                    "code": 0,
                    "notificationUrl": "https://account.xiaomi.com/fe/service/identity/authStart?context=ctx1",
                })
            if "/pass/getCode" in url:
                return 200, {"Content-Type": "image/png"}, _PNG_1X1
            if "identity/authStart" in url:
                return 200, {}, b""
            if "identity/list" in url:
                return _mi_json({"code": 0, "flag": 4})
            if "identity/auth/verifyPhone" in url:
                return _mi_json({"code": 0, "location": "https://account.xiaomi.com/sts?ticket=ok"})
            if "identity/auth/sendPhoneTicket" in url:
                return _mi_json({"code": 0})
            if "identity/result/check" in url:
                return _mi_json({"code": 0, "options": [4]})
            if "/sts?ticket=ok" in url:
                return _mi_json(
                    {"code": 0, "userId": "654321", "cUserId": "cuid-pw"},
                    headers={"Set-Cookie": f"passToken={pt_secret}; Path=/pass; userId=654321"},
                )
            return _mi_json({"code": 0, "data": {}})

        self.http_handler = handler
        miot_calls = []
        self.api.miot = lambda path, data=None, **_kwargs: (miot_calls.append((path, data)) or {
            "success": True, "state": "success", "account_id": "654321",
        })

        st, start = self.post("password/start", account="demo@example.com", password=pw_secret)
        self.assertEqual(st, 200)
        self.assertEqual(start["status"], "captcha_required")
        flow_id = start["flowId"]

        st, refreshed = self.post("password/captcha-refresh", flowId=flow_id)
        self.assertEqual(st, 200)
        self.assertTrue(refreshed["captchaDataUrl"].startswith("data:image/png;base64,"))

        st, cancelled = self.post("password/cancel", flowId=flow_id)
        self.assertEqual((st, cancelled["cancelled"]), (200, True))
        self.assertEqual(self.get("password/twofa-status", f"flowId={flow_id}")[0], 404)
        self.assertNotIn(pw_secret, str(self.logger.log.call_args_list))
        self.assertNotIn(pt_secret, str(self.logger.log.call_args_list))

        # Manual import without passToken must fail, while valid import up to 64 KiB succeeds.
        bad_st, bad_res = self.post("import", userId="123456")
        self.assertEqual(bad_st, 400)
        self.assertIn("passToken", bad_res["error"])

        padding = "x" * 20000
        curl_text = f"curl 'https://i.mi.com/{padding}' -H 'Cookie: userId=123456; passToken={pt_secret}; cUserId=cuid-imp'"
        self.assertGreater(len(json.dumps({"curlText": curl_text}).encode("utf-8")), 16384)
        self.assertLess(len(json.dumps({"curlText": curl_text}).encode("utf-8")), 65536)

        ok_st, ok_res = self.post("import", curlText=curl_text)
        self.assertEqual(ok_st, 200)
        self.assertEqual(ok_res["account"]["id"], "123456")
        self.assertEqual(miot_calls[-1][0], "/auth/token")
        self.assertEqual(miot_calls[-1][1]["pass_token"], pt_secret)
        self.assertEqual(miot_calls[-1][1]["c_user_id"], "cuid-imp")
        self.assertNotIn(pt_secret, json.dumps(ok_res))

        too_big_st, _ = self.post("import", curlText="a" * 70000)
        self.assertEqual(too_big_st, 413)

    def test_miot_qr_protocol(self):
        subprocess.run([fixture._find_node(), str(Path(__file__).with_suffix(".cjs"))], check=True)
