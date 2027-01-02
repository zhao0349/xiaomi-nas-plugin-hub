"""Offline password identity-list, trust-device, push-poll, and cooldown tests."""

from __future__ import annotations

import json
import socket
import threading
import unittest
import urllib.error
import urllib.parse
from typing import Any
from unittest import mock

from hub.services import xiaomi_auth
from tests.test_micloudbackup_backend import auth, mcb_app, service
from tests.test_micloudbackup_captcha_refresh import _Passport, _headers, _json


class PasswordCaptchaIdentityFlowTest(unittest.TestCase):
    def make_manager(self, passport: _Passport) -> auth.PasswordLoginManager:
        return auth.PasswordLoginManager(
            on_completed=lambda _session, _relogin: {"accountId": "fixture"},
            http_fn=passport.http,
        )

    def test_official_password_and_identity_error_copy_mappings(self) -> None:
        for code, expected_fragment, expected_status in (
            (70016, "账号或密码错误", 401),
            (20003, "账号不存在", 401),
            (70002, "未设置登录密码", 401),
            (350008, "冻结", 403),
            (20024, "过于频繁", 429),
            (87001, "图形验证码错误", 400),
            (70084, "客户端版本受限", 400),
        ):
            with self.subTest(login_code=code):
                def http(url: str, **_kw: Any):
                    path = urllib.parse.urlsplit(url).path
                    if path == "/pass/serviceLogin":
                        return 200, _headers(), _json({"sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "s", "qs": "q"})
                    return 200, _headers(), _json({"code": code, "desc": "登录验证失败"})

                mgr = auth.PasswordLoginManager(http_fn=http, on_completed=lambda *_: self.fail("unexpected login"))
                with self.assertRaises(auth.MiCloudError) as err:
                    mgr.start("fixture@example.invalid", "fixture")
                self.assertEqual((err.exception.code, err.exception.status), ("LOGIN_FAILED", expected_status))
                self.assertIn(expected_fragment, err.exception.message)

        # Identity send 20024 with cooldown seconds, 70022 daily limit, 10023 quota, 24017/24018
        for stage, channel, code, values, expected_code, expected_status, fragment in (
            ("send", "phone", 20024, {"wt": 60}, "LOGIN_2FA_SEND_FAILED", 429, "约 60 秒后可重试"),
            ("send", "phone", 70022, None, "LOGIN_2FA_SEND_FAILED", 429, "短信"),
            ("send", "email", 70022, None, "LOGIN_2FA_SEND_FAILED", 429, "邮件"),
            ("send", "phone", 10023, None, "LOGIN_2FA_SEND_FAILED", 429, "错误次数过多"),
            ("list", "", 24017, None, "LOGIN_FLOW_NOT_FOUND", 404, "已过期"),
            ("verify", "phone", 24018, None, "LOGIN_FAILED", 400, "账号一致"),
            ("verify", "phone", 70016, None, "LOGIN_2FA_WRONG", 400, "错误或已过期"),
        ):
            with self.subTest(stage=stage, channel=channel, code=code):
                got_code, got_msg, got_status = xiaomi_auth._format_identity_error(code, stage=stage, channel=channel, values=values)
                self.assertEqual((got_code, got_status), (expected_code, expected_status))
                self.assertIn(fragment, got_msg)

        self.assertIn("已过期", xiaomi_auth._format_qr_poll_error(70024))
        self.assertIn("冻结", xiaomi_auth._format_qr_poll_error(350008))

    def test_identity_list_code2_direct_bypass_and_preflight_failure(self) -> None:
        # code=0 with location bypasses challenge directly (even if flag is present),
        # while code=0 + reason=2 + location requires unsupported web validation.
        completed: list[dict[str, Any]] = []

        def http_bypass(url: str, **_kw: Any):
            path = urllib.parse.urlsplit(url).path
            if path == "/pass/serviceLogin":
                return 200, _headers(), _json({"sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "s", "qs": "q"})
            if path == "/pass/serviceLoginAuth2":
                return 200, _headers(), _json({"notificationUrl": "/fe/service/identity/authStart"})
            if path == "/identity/list":
                return 200, _headers(), _json({"code": 0, "flag": 4, "location": "https://account.xiaomi.com/pass/done"})
            if path == "/pass/done":
                return 200, _headers("userId=100", "passToken=direct_pt"), b"ok"
            raise AssertionError(path)

        mgr = auth.PasswordLoginManager(http_fn=http_bypass, on_completed=lambda s, *_: completed.append(s) or {"accountId": "ok"})
        res = mgr.start("u@example.invalid", "pw")
        self.assertEqual(res["status"], "completed")
        self.assertEqual(completed[0]["accountCookies"]["passToken"], "direct_pt")

        def http_reason2(url: str, **_kw: Any):
            path = urllib.parse.urlsplit(url).path
            if path == "/pass/serviceLogin":
                return 200, _headers(), _json({"sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "s", "qs": "q"})
            if path == "/pass/serviceLoginAuth2":
                return 200, _headers(), _json({"notificationUrl": "/fe/service/identity/authStart"})
            if path == "/identity/list":
                return 200, _headers(), _json({"code": 0, "reason": 2, "location": "https://account.xiaomi.com/pass/done"})
            raise AssertionError(path)

        mgr_r2 = auth.PasswordLoginManager(http_fn=http_reason2, on_completed=lambda *_: self.fail("unexpected login"))
        with self.assertRaises(auth.MiCloudError) as err_r2:
            mgr_r2.start("u@example.invalid", "pw")
        self.assertEqual((err_r2.exception.code, err_r2.exception.status), ("LOGIN_2FA_UNSUPPORTED", 400))

        # showFastUpdateEmailLink excludes SMS (4) from selectable channels
        def http_hide_sms(url: str, **_kw: Any):
            path = urllib.parse.urlsplit(url).path
            if path == "/pass/serviceLogin":
                return 200, _headers(), _json({"sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "s", "qs": "q"})
            if path == "/pass/serviceLoginAuth2":
                return 200, _headers(), _json({"notificationUrl": "/fe/service/identity/authStart"})
            if path == "/identity/list":
                return 200, _headers(), _json({"code": 2, "options": [4, 8], "showFastUpdateEmailLink": True})
            if path == "/identity/auth/verifyEmail":
                return 200, _headers(), _json({"code": 0, "maskedEmail": "u***@example.com"})
            if path == "/identity/auth/sendEmailTicket":
                return 200, _headers(), _json({"code": 0, "data": {"wt": 25}})
            raise AssertionError(path)

        mgr_hs = auth.PasswordLoginManager(http_fn=http_hide_sms, on_completed=lambda *_: self.fail("unexpected login"))
        hs_res = mgr_hs.start("u@example.invalid", "pw")
        self.assertEqual(hs_res["channel"], "email")
        self.assertEqual(hs_res["challengeSent"], True)
        self.assertEqual(hs_res["resendCooldownSec"], 25)
        self.assertEqual([c["channel"] for c in hs_res["availableChannels"]], ["email"])

        # preflight non-zero stops before sendPhoneTicket
        calls: list[str] = []

        def http_preflight_fail(url: str, **_kw: Any):
            path = urllib.parse.urlsplit(url).path
            calls.append(path)
            if path == "/pass/serviceLogin":
                return 200, _headers(), _json({"sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "s", "qs": "q"})
            if path == "/pass/serviceLoginAuth2":
                return 200, _headers(), _json({"notificationUrl": "/fe/service/identity/authStart"})
            if path == "/identity/list":
                return 200, _headers(), _json({"code": 2, "options": [4]})
            if path == "/identity/auth/verifyPhone":
                return 200, _headers(), _json({"code": 21307})
            raise AssertionError(f"unexpected call: {path}")

        mgr2 = auth.PasswordLoginManager(http_fn=http_preflight_fail, on_completed=lambda *_: self.fail("unexpected login"))
        with self.assertRaises(auth.MiCloudError) as err:
            mgr2.start("u@example.invalid", "pw")
        self.assertEqual(err.exception.code, "LOGIN_FLOW_NOT_FOUND")
        self.assertNotIn("/identity/auth/sendPhoneTicket", calls)

    def test_trust_device_code_flow_and_multichannel_switch_after_send_20024(self) -> None:
        completed: list[dict[str, Any]] = []
        sent_paths: list[str] = []
        device_verify_forms: list[dict[str, list[str]]] = []

        def http(url: str, *, method: str = "GET", headers: dict[str, str] | None = None,
                 data: bytes | None = None, timeout: float = 30.0):
            parsed = urllib.parse.urlsplit(url)
            path = parsed.path
            form = urllib.parse.parse_qs((data or b"").decode("utf-8"))
            if path == "/pass/serviceLogin":
                return 200, _headers(), _json({"sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "s", "qs": "q"})
            if path == "/pass/serviceLoginAuth2":
                return 200, _headers(), _json({"notificationUrl": "/fe/service/identity/authStart"})
            if path == "/identity/list":
                return 200, _headers(), _json({"code": 2, "options": [33554432, 4, 8]})
            if path == "/identity/auth/deviceAuth" and method == "GET":
                self.assertIn("_flag=33554432", parsed.query)
                return 200, _headers(), _json({
                    "code": 0,
                    "type": "code",
                    "pushUrl": "https://account.xiaomi.com/identity/auth/pushCode",
                    "devices": ["Xiaomi 14"],
                })
            if path == "/identity/auth/verifyPhone" and method == "GET":
                return 200, _headers(), _json({"code": 0, "maskedPhone": "138****0000"})
            if path == "/identity/auth/verifyEmail" and method == "GET":
                return 200, _headers(), _json({"code": 0, "maskedEmail": "u***@example.com"})
            if path == "/identity/auth/pushCode":
                sent_paths.append(path)
                return 200, _headers(), _json({"code": 0})
            if path == "/identity/auth/sendPhoneTicket":
                sent_paths.append(path)
                return 200, _headers(), _json({"code": 20024, "values": {"wt": 30}})
            if path == "/identity/auth/sendEmailTicket":
                sent_paths.append(path)
                return 200, _headers(), _json({"code": 0})
            if path == "/identity/auth/deviceAuth" and method == "POST":
                device_verify_forms.append(form)
                if form.get("ticket") == ["000000"]:
                    return 200, _headers(), _json({"code": 70014})
                return 200, _headers("userId=200", "passToken=dev_pt"), _json({"code": 0})
            raise AssertionError(f"unexpected {method} {url}")

        mgr = auth.PasswordLoginManager(http_fn=http, on_completed=lambda s, *_: completed.append(s) or {"accountId": "dev"})
        res = mgr.start("u@example.invalid", "pw")
        self.assertEqual(res["status"], "twofa_required")
        self.assertEqual(res["channel"], "device_code")
        self.assertEqual(res["challengeSent"], False)
        self.assertEqual(res["devices"], ["Xiaomi 14"])
        self.assertEqual([c["channel"] for c in res["availableChannels"]], ["device_code", "phone", "email"])
        self.assertEqual(sent_paths, [])

        # Submitting before explicitly sending/selecting must be rejected while keeping the flow
        with self.assertRaises(auth.MiCloudError) as unsent_err:
            mgr.verify_2fa(res["flowId"], "654321")
        self.assertEqual(unsent_err.exception.code, "LOGIN_INVALID_INPUT")

        # Switch to phone -> hits 20024 rate limit, flow MUST remain alive so user can switch to email
        with self.assertRaises(auth.MiCloudError) as rate_err:
            mgr.select_2fa_channel(res["flowId"], "phone")
        self.assertEqual(rate_err.exception.code, "LOGIN_2FA_SEND_FAILED")
        self.assertEqual(rate_err.exception.status, 429)
        self.assertIn("约 30 秒后可重试", rate_err.exception.message)

        switched = mgr.select_2fa_channel(res["flowId"], "email")
        self.assertEqual(switched["channel"], "email")
        self.assertEqual(switched["challengeSent"], True)

        # Switch back to device_code and verify wrong -> right code
        back = mgr.select_2fa_channel(res["flowId"], "device_code")
        self.assertEqual(back["channel"], "device_code")
        self.assertEqual(back["challengeSent"], True)
        with self.assertRaises(auth.MiCloudError) as wrong:
            mgr.verify_2fa(res["flowId"], "000000")
        self.assertEqual(wrong.exception.code, "LOGIN_2FA_WRONG")

        done = mgr.verify_2fa(res["flowId"], "654321")
        self.assertEqual(done["status"], "completed")
        self.assertEqual(device_verify_forms[-1]["_flag"], ["33554432"])
        self.assertEqual(device_verify_forms[-1]["type"], ["code"])
        self.assertEqual(device_verify_forms[-1]["ticket"], ["654321"])
        self.assertEqual(completed[0]["accountCookies"]["passToken"], "dev_pt")

    def test_push_payload_accepts_only_json_or_the_official_single_jsonp_call(self) -> None:
        parse = auth.PasswordLoginManager._parse_jsonp_or_json
        for body in (b'{"code":70016}', b' miAccFactorPushHandler( {"code":70016} ); '):
            self.assertEqual(parse(body), {"code": 70016})
        for body in (
            b'otherCallback({"code":0})',
            b'miAccFactorPushHandler({"code":0}); more()',
            b'miAccFactorPushHandler({"code":0}, {})',
            b'miAccFactorPushHandler([{"code":0}])',
        ):
            with self.subTest(body=body):
                self.assertIsNone(parse(body))

    def test_trust_device_push_poll_jsonp_and_cancel_and_router(self) -> None:
        polls = 0
        completed: list[dict[str, Any]] = []
        poll_started = threading.Event()
        release_cancel = threading.Event()
        mode = "succeed"

        def http(url: str, *, method: str = "GET", headers: dict[str, str] | None = None,
                 data: bytes | None = None, timeout: float = 30.0):
            nonlocal polls
            parsed = urllib.parse.urlsplit(url)
            path = parsed.path
            form = urllib.parse.parse_qs((data or b"").decode("utf-8"))
            if path == "/pass/serviceLogin":
                return 200, _headers(), _json({"sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "s", "qs": "q"})
            if path == "/pass/serviceLoginAuth2":
                return 200, _headers(), _json({"notificationUrl": "/fe/service/identity/authStart"})
            if path == "/identity/list":
                return 200, _headers(), _json({"code": 2, "options": [33554432]})
            if path == "/identity/auth/deviceAuth" and method == "GET":
                return 200, _headers(), _json({
                    "code": 0,
                    "type": "push",
                    "pushUrl": "https://account.xiaomi.com/identity/auth/pushStart",
                    "lp": "https://lp.account.xiaomi.com/identity/lp",
                    "deviceInfo": [{"modelName": "Xiaomi 14 Pro"}],
                })
            if path == "/identity/auth/pushStart":
                return 200, _headers(), b""
            if path == "/identity/lp":
                polls += 1
                poll_started.set()
                if mode == "cancel":
                    release_cancel.wait(2.0)
                    return 200, _headers(), b'miAccFactorPushHandler({"code":70016})'
                if polls == 1:
                    return 200, _headers(), b'miAccFactorPushHandler({"code":70016})'
                return 200, _headers(), b'miAccFactorPushHandler({"code":0,"confirmResult":"push_tok"})'
            if path == "/identity/auth/deviceAuth" and method == "POST":
                self.assertEqual(form["_flag"], ["33554432"])
                self.assertEqual(form["type"], ["push"])
                self.assertEqual(form["confirmResult"], ["push_tok"])
                return 200, _headers("userId=300", "passToken=push_pt"), _json({"code": 0})
            raise AssertionError(f"unexpected {method} {url}")

        mgr = auth.PasswordLoginManager(http_fn=http, on_completed=lambda s, *_: completed.append(s) or {"accountId": "push"})
        res = mgr.start("u@example.invalid", "pw")
        self.assertEqual(res["channel"], "device_push")
        self.assertEqual(res["devices"], ["Xiaomi 14 Pro"])

        # Wait for background poll completion
        status = None
        for _ in range(50):
            status = mgr.twofa_status(res["flowId"])
            if status["status"] == "completed":
                break
            threading.Event().wait(0.05)
        self.assertIsNotNone(status)
        self.assertEqual(status["status"], "completed")
        self.assertEqual(status["account"]["accountId"], "push")
        self.assertEqual(completed[0]["accountCookies"]["passToken"], "push_pt")

        # Test router hooks and cancel()
        fake_svc = mock.Mock()
        fake_svc.password_login_twofa_status.side_effect = (
            lambda fid: service.MiCloudBackupService.password_login_twofa_status(mock.Mock(_password_manager=mgr), fid)
        )
        fake_svc.password_login_twofa_select.side_effect = (
            lambda body: service.MiCloudBackupService.password_login_twofa_select(mock.Mock(_password_manager=mgr), body)
        )
        fake_svc.password_login_cancel.side_effect = (
            lambda fid: service.MiCloudBackupService.password_login_cancel(mock.Mock(_password_manager=mgr), fid)
        )
        routed_status = mcb_app._dispatch_get(fake_svc, "/api/accounts/login-password/twofa-status", {"flowId": res["flowId"]})
        self.assertEqual(routed_status["status"], "completed")
        self.assertEqual(
            mcb_app._dispatch_post(fake_svc, "/api/accounts/login-password/cancel", {"flowId": res["flowId"]}),
            {"cancelled": True},
        )
        with self.assertRaises(auth.MiCloudError):
            mgr.twofa_status(res["flowId"])

        mode = "cancel"
        poll_started.clear()
        res2 = mgr.start("u@example.invalid", "pw")
        self.assertTrue(poll_started.wait(2.0))
        mgr.cancel(res2["flowId"])
        release_cancel.set()
        self.assertNotIn(res2["flowId"], mgr._flows)
        with self.assertRaises(auth.MiCloudError) as err:
            mgr.twofa_status(res2["flowId"])
        self.assertEqual(err.exception.code, "LOGIN_FLOW_NOT_FOUND")

    def test_device_auth_accepts_non_code_type_relative_or_omitted_push_url_and_rejects_untrusted(self) -> None:
        for dev_type, push_url, push_body, expect_form_type in (
            ("verifyCode", "identity/auth/pushCode", b"", "verifyCode"),
            ("cmc", "/identity/auth/pushCode", _json({"code": 0}), "cmc"),
            ("", "", b"", None),
        ):
            with self.subTest(dev_type=dev_type, push_url=push_url):
                seen_push_urls: list[str] = []
                verify_forms: list[dict[str, list[str]]] = []

                def http(url: str, *, method: str = "GET", headers: dict[str, str] | None = None,
                         data: bytes | None = None, timeout: float = 30.0):
                    parsed = urllib.parse.urlsplit(url)
                    path = parsed.path
                    if path == "/pass/serviceLogin":
                        return 200, _headers(), _json({"sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "s", "qs": "q"})
                    if path == "/pass/serviceLoginAuth2":
                        return 200, _headers(), _json({"notificationUrl": "/fe/service/identity/authStart"})
                    if path == "/identity/list":
                        return 200, _headers(), _json({"code": 2, "options": [33554432]})
                    if path == "/identity/auth/deviceAuth" and method == "GET":
                        body: dict[str, Any] = {"code": 0}
                        if dev_type:
                            body["type"] = dev_type
                        if push_url:
                            body["pushUrl"] = push_url
                        return 200, _headers(), _json(body)
                    if path == "/identity/auth/pushCode":
                        seen_push_urls.append(url)
                        return 200, _headers(), push_body
                    if path == "/identity/auth/deviceAuth" and method == "POST":
                        verify_forms.append(urllib.parse.parse_qs((data or b"").decode("utf-8")))
                        return 200, _headers("userId=400", "passToken=dc_pt"), _json({"code": 0})
                    raise AssertionError(f"unexpected {method} {url}")

                mgr = auth.PasswordLoginManager(http_fn=http, on_completed=lambda *_: {"accountId": "dc"})
                res = mgr.start("u@example.invalid", "pw")
                self.assertEqual(res["channel"], "device_code")
                self.assertEqual(res["challengeSent"], True)
                if push_url:
                    self.assertEqual(seen_push_urls, ["https://account.xiaomi.com/identity/auth/pushCode"])
                else:
                    self.assertEqual(seen_push_urls, [])

                done = mgr.verify_2fa(res["flowId"], "123456")
                self.assertEqual(done["status"], "completed")
                if expect_form_type is None:
                    self.assertNotIn("type", verify_forms[0])
                else:
                    self.assertEqual(verify_forms[0]["type"], [expect_form_type])

        # Untrusted pushUrl must be rejected with UNTRUSTED_ENDPOINT
        def http_evil(url: str, **_kw: Any):
            path = urllib.parse.urlsplit(url).path
            if path == "/pass/serviceLogin":
                return 200, _headers(), _json({"sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "s", "qs": "q"})
            if path == "/pass/serviceLoginAuth2":
                return 200, _headers(), _json({"notificationUrl": "/fe/service/identity/authStart"})
            if path == "/identity/list":
                return 200, _headers(), _json({"code": 2, "options": [33554432]})
            if path == "/identity/auth/deviceAuth":
                return 200, _headers(), _json({"code": 0, "type": "cmc", "pushUrl": "https://evil.example/push"})
            raise AssertionError(url)

        mgr_evil = auth.PasswordLoginManager(http_fn=http_evil, on_completed=lambda *_: self.fail("unexpected login"))
        with self.assertRaises(auth.MiCloudError) as err:
            mgr_evil.start("u@example.invalid", "pw")
        self.assertEqual(err.exception.code, "UNTRUSTED_ENDPOINT")

    def test_ticket_retry_and_server_cooldown_are_scoped_to_channel_and_flow(self) -> None:
        calls: list[tuple[str, str]] = []

        def http(url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None, **_kw: Any):
            parsed = urllib.parse.urlsplit(url)
            path = parsed.path
            if path == "/pass/serviceLogin":
                return 200, _headers(), _json({"sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "s", "qs": "q"})
            if path == "/pass/serviceLoginAuth2":
                return 200, _headers(), _json({"notificationUrl": "/fe/service/identity/authStart"})
            if path == "/identity/list":
                return 200, _headers(), _json({"code": 2, "options": [4, 8]})
            if path in ("/identity/auth/verifyPhone", "/identity/auth/verifyEmail"):
                return 200, _headers(), _json({"code": 0})
            if path in ("/identity/auth/sendPhoneTicket", "/identity/auth/sendEmailTicket"):
                channel = "phone" if "Phone" in path else "email"
                retry = urllib.parse.parse_qs((data or b"").decode())["retry"][0]
                calls.append((channel, retry))
                if channel == "email":
                    self.assertEqual(parsed.query, "_dc=1700000000500")
                    if retry == "0":
                        return 200, _headers("fixture_session=renewed; Path=/"), _json({"code": 20024, "values": {"wt": 5}})
                    self.assertIn("fixture_session=renewed", (headers or {}).get("Cookie", ""))
                    return 200, _headers(), _json({"code": 0, "data": {"wt": "invalid"}})
                return 200, _headers(), _json({"code": 0, "data": {"wt": "60"}})
            raise AssertionError(path)

        mgr = auth.PasswordLoginManager(http_fn=http, on_completed=lambda *_: self.fail("unexpected login"))
        with mock.patch.object(auth.time, "time", return_value=1700000000.5), \
                mock.patch.object(auth.time, "monotonic", return_value=100) as clock:
            initial = mgr.start("fixture@example.invalid", "fixture")
            self.assertFalse(initial["challengeSent"])
            self.assertNotIn("resendCooldownSec", initial)
            fid = initial["flowId"]
            self.assertEqual(mgr.select_2fa_channel(fid, "phone")["resendCooldownSec"], 60)
            clock.return_value = 110.5
            rate = mgr.select_2fa_channel(fid, "email")
            self.assertEqual(rate["channel"], "phone")
            self.assertTrue(rate["challengeSent"])
            self.assertIn("sendError", rate)
            self.assertEqual(mgr.select_2fa_channel(fid, "phone")["resendCooldownSec"], 50)
            still_limited = mgr.select_2fa_channel(fid, "email")
            self.assertEqual(still_limited["channel"], "phone")
            self.assertIn("sendError", still_limited)
            clock.return_value = 116
            self.assertNotIn("resendCooldownSec", mgr.select_2fa_channel(fid, "email"))
            self.assertEqual(calls, [("phone", "0"), ("email", "0"), ("email", "1")])
            clock.return_value = 160
            self.assertEqual(mgr.select_2fa_channel(fid, "phone")["resendCooldownSec"], 60)
            fresh = mgr.start("fixture@example.invalid", "fixture")["flowId"]
            mgr.select_2fa_channel(fresh, "phone")
            self.assertEqual(calls[-2:], [("phone", "1"), ("phone", "0")])


if __name__ == "__main__":
    unittest.main()
