"""Offline password challenge refresh tests; all responses are synthetic."""

from __future__ import annotations

import email.message
import http.client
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


def _json(payload: dict[str, Any]) -> bytes:
    return ("&&&START&&&" + json.dumps(payload)).encode("utf-8")


def _headers(*cookies: str) -> email.message.Message:
    result = email.message.Message()
    for cookie in cookies:
        result.add_header("Set-Cookie", cookie)
    return result


class _Passport:
    def __init__(self) -> None:
        self.captcha_url = "/pass/getCode?style=login"
        self.image_count = 0
        self.init_count = 0
        self.submit_count = 0
        self.images_ok = True
        self.invalid_submit = False
        self.initial_image_response: tuple[int, bytes] | None = None
        self.refresh_started: threading.Event | None = None
        self.refresh_release: threading.Event | None = None
        self.requests: list[tuple[str, str]] = []
        self.challenge_cookies: list[str] = []
        self.submit_cookies: list[str] = []
        self.codes: list[str] = []

    def http(
        self, url: str, *, method: str = "GET", headers: dict[str, str] | None = None,
        data: bytes | None = None, timeout: float = 30.0,
    ) -> tuple[int, Any, bytes]:
        headers = headers or {}
        cookie = headers.get("Cookie", "")
        path = urllib.parse.urlsplit(url).path
        self.requests.append((method, path))
        if path == "/pass/serviceLogin":
            self.init_count += 1
            return 200, _headers("init=fixture; Path=/"), _json({
                "sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "fixture", "qs": "fixture",
            })
        if path == "/pass/serviceLoginAuth2":
            self.submit_count += 1
            self.submit_cookies.append(cookie)
            form = urllib.parse.parse_qs((data or b"").decode("utf-8"))
            self.codes.append(form.get("captCode", [""])[0])
            if self.invalid_submit and form.get("captCode"):
                return 200, _headers("ick=; Max-Age=0"), _json({"code": 1, "desc": "challenge rejected"})
            if form.get("captCode"):
                return 200, _headers(), _json({"code": 0, "userId": "100", "passToken": "fixture"})
            return 200, _headers("session=fixture; Path=/"), _json({"captchaUrl": self.captcha_url})
        if path == "/pass/getCode":
            self.image_count += 1
            self.challenge_cookies.append(cookie)
            if self.image_count >= 2 and self.refresh_started is not None:
                self.refresh_started.set()
                assert self.refresh_release is not None
                if not self.refresh_release.wait(3):
                    raise AssertionError("refresh was not released")
            if self.initial_image_response is not None:
                status, body = self.initial_image_response
                return status, _headers("ick=fixture"), body
            if not self.images_ok:
                return 502, _headers("ick=; Max-Age=0"), b"error page"
            assert "no-cache" in headers["Cache-Control"]
            if self.image_count == 1:
                out = _headers("ick=first; Path=/", "stale=fixture; Path=/")
            else:
                out = _headers("ick=next; Path=/", "stale=; Max-Age=0")
            return 200, out, b"\x89PNG\r\n\x1a\n" + bytes([self.image_count]) * 16
        raise AssertionError(f"unexpected fixture path: {path}")


class PasswordCaptchaRefreshTest(unittest.TestCase):
    def make_manager(self, passport: _Passport) -> auth.PasswordLoginManager:
        return auth.PasswordLoginManager(
            on_completed=lambda _session, _relogin: {"accountId": "fixture"},
            http_fn=passport.http,
        )

    def test_refresh_rotates_image_and_session_cookies_without_resubmitting_password(self) -> None:
        up = _Passport()
        mgr = self.make_manager(up)
        first = mgr.start("fixture@example.invalid", "fixture")
        self.assertEqual(first["status"], "captcha_required")
        next_img = mgr.refresh_captcha(first["flowId"])
        self.assertEqual(next_img["flowId"], first["flowId"])
        self.assertNotEqual(next_img["captchaDataUrl"], first["captchaDataUrl"])
        self.assertEqual((up.init_count, up.submit_count, up.image_count), (1, 1, 2))
        self.assertIn("ick=first", up.challenge_cookies[1])
        self.assertIn("session=fixture", up.challenge_cookies[1])
        done = mgr.start("fixture@example.invalid", "fixture", captcha_code="USER", flow_id=next_img["flowId"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(up.codes[-1], "USER")
        self.assertIn("ick=next", up.submit_cookies[-1])
        self.assertNotIn("stale=", up.submit_cookies[-1])
        with self.assertRaises(auth.MiCloudError) as err:
            mgr.refresh_captcha(next_img["flowId"])
        self.assertEqual(err.exception.code, "LOGIN_FLOW_NOT_FOUND")

    def test_blank_error_and_untrusted_images_never_publish_a_challenge(self) -> None:
        for fixture in [(200, b""), (200, b"<html>not an image</html>"), (403, b"bad")]:
            with self.subTest(response=fixture):
                up = _Passport()
                up.initial_image_response = fixture
                mgr = self.make_manager(up)
                with self.assertRaises(auth.MiCloudError) as err:
                    mgr.start("fixture@example.invalid", "fixture")
                self.assertEqual(err.exception.code, "LOGIN_CAPTCHA_FETCH_FAILED")
                self.assertFalse(mgr._flows)
        for bad_url in ("//example.invalid/getCode", "https://account.xiaomi.com:bogus/pass/getCode",
                        "https://i.mi.com/pass/getCode", "https://fixture@account.xiaomi.com/pass/getCode"):
            with self.subTest(url=bad_url):
                up = _Passport()
                up.captcha_url = bad_url
                mgr = self.make_manager(up)
                with self.assertRaises(auth.MiCloudError) as err:
                    mgr.start("fixture@example.invalid", "fixture")
                self.assertEqual(err.exception.code, "UNTRUSTED_ENDPOINT")
                self.assertEqual(up.image_count, 0)

    def test_expired_flow_and_failed_refresh_require_a_new_login(self) -> None:
        up = _Passport()
        mgr = self.make_manager(up)
        with mock.patch.object(auth.time, "monotonic", return_value=100.0):
            first = mgr.start("fixture@example.invalid", "fixture")
        with mock.patch.object(auth.time, "monotonic", return_value=699.0):
            mgr.refresh_captcha(first["flowId"])
        with mock.patch.object(auth.time, "monotonic", return_value=1300.0):
            with self.assertRaises(auth.MiCloudError) as err:
                mgr.start("fixture@example.invalid", "fixture", captcha_code="USER", flow_id=first["flowId"])
            self.assertEqual((err.exception.code, err.exception.status), ("LOGIN_FLOW_NOT_FOUND", 404))
        self.assertEqual(up.init_count, 1)
        self.assertEqual(up.submit_count, 1)

        current = mgr.start("fixture@example.invalid", "fixture")
        up.images_ok = False
        with self.assertRaises(auth.MiCloudError) as err:
            mgr.refresh_captcha(current["flowId"])
        self.assertEqual(err.exception.code, "LOGIN_FLOW_NOT_FOUND")
        with self.assertRaises(auth.MiCloudError) as err:
            mgr.start("fixture@example.invalid", "fixture", flow_id=current["flowId"], captcha_code="USER")
        self.assertEqual(err.exception.code, "LOGIN_FLOW_NOT_FOUND")
        self.assertEqual(up.submit_count, 2)

    def test_stale_invalid_submission_or_wrong_account_cannot_reuse_flow(self) -> None:
        up = _Passport()
        mgr = self.make_manager(up)
        first = mgr.start("fixture@example.invalid", "fixture")
        with self.assertRaises(auth.MiCloudError) as err:
            mgr.start("another@example.invalid", "fixture", flow_id=first["flowId"], captcha_code="USER")
        self.assertEqual(err.exception.code, "LOGIN_FLOW_NOT_FOUND")
        self.assertEqual(up.submit_count, 1)
        up.invalid_submit = True
        with self.assertRaises(auth.MiCloudError) as err:
            mgr.start("fixture@example.invalid", "fixture", flow_id=first["flowId"], captcha_code="USER")
        self.assertEqual((err.exception.code, err.exception.status), ("LOGIN_FAILED", 401))
        self.assertIn("challenge rejected", err.exception.message)
        with self.assertRaises(auth.MiCloudError) as expired:
            mgr.refresh_captcha(first["flowId"])
        self.assertEqual(expired.exception.code, "LOGIN_FLOW_NOT_FOUND")
        with self.assertRaises(auth.MiCloudError) as expired:
            mgr.start("fixture@example.invalid", "fixture", flow_id=first["flowId"], captcha_code="USER")
        self.assertEqual(expired.exception.code, "LOGIN_FLOW_NOT_FOUND")
        self.assertEqual(up.submit_count, 2)
        self.assertEqual(up.init_count, 1)

    def test_password_continuation_binds_both_account_and_relogin_target(self) -> None:
        for original, changed in ((None, "acc_1"), ("acc_1", None), ("acc_1", "acc_2")):
            with self.subTest(original=original, changed=changed):
                passport = _Passport()
                completed: list[str | None] = []
                mgr = auth.PasswordLoginManager(
                    http_fn=passport.http,
                    on_completed=lambda _session, relogin: completed.append(relogin) or {"accountId": "fixture"},
                )
                fid = mgr.start("fixture", "fixture", relogin_account_id=original)["flowId"]
                with self.assertRaises(auth.MiCloudError) as err:
                    mgr.start("fixture", "fixture", flow_id=fid, captcha_code="USER", relogin_account_id=changed)
                self.assertEqual(err.exception.code, "LOGIN_FLOW_NOT_FOUND")
                self.assertEqual(passport.submit_count, 1)
                self.assertEqual(mgr.refresh_captcha(f" {fid} ")["flowId"], fid)
                self.assertEqual(mgr.start(
                    "fixture", "fixture", flow_id=f" {fid} ", captcha_code="USER", relogin_account_id=original,
                )["status"], "completed")
                self.assertEqual(completed, [original])

    def test_refresh_only_keeps_flow_on_preconnection_failure(self) -> None:
        for failure, keep in (
            (urllib.error.URLError(socket.gaierror("synthetic DNS failure")), True),
            (ConnectionRefusedError("synthetic refusal"), True),
            (TimeoutError("synthetic timeout"), False),
            (http.client.IncompleteRead(b"partial"), False),
            (http.client.BadStatusLine("synthetic"), False),
            (http.client.ResponseNotReady(), False),
        ):
            with self.subTest(failure=type(failure).__name__):
                passport = _Passport()
                fail = False

                def transport(url: str, **kwargs: Any):
                    if fail and urllib.parse.urlsplit(url).path == "/pass/getCode":
                        raise failure
                    return passport.http(url, **kwargs)

                mgr = auth.PasswordLoginManager(http_fn=transport, on_completed=lambda *_: {"accountId": "fixture"})
                challenge = mgr.start("fixture", "fixture")
                fid = challenge["flowId"]
                fail = True
                with self.assertRaises(auth.MiCloudError) as err:
                    mgr.refresh_captcha(fid)
                expected = ("LOGIN_CAPTCHA_FETCH_FAILED", 502) if keep else ("LOGIN_FLOW_NOT_FOUND", 404)
                self.assertEqual((err.exception.code, err.exception.status), expected)
                fail = False
                if keep:
                    image = mgr.refresh_captcha(fid)
                    self.assertNotEqual(image["captchaDataUrl"], challenge["captchaDataUrl"])
                    self.assertEqual(mgr.start("fixture", "fixture", flow_id=fid, captcha_code="USER")["status"], "completed")
                else:
                    with self.assertRaises(auth.MiCloudError) as expired:
                        mgr.refresh_captcha(fid)
                    self.assertEqual(expired.exception.code, "LOGIN_FLOW_NOT_FOUND")
                    self.assertEqual(passport.image_count, 1)

    def test_consumed_captcha_preserves_reason_for_login_or_ticket_failure(self) -> None:
        for expected, status in (
            ("LOGIN_FAILED", 401), ("LOGIN_2FA_SEND_FAILED", 502), ("LOGIN_2FA_UNSUPPORTED", 400),
        ):
            with self.subTest(code=expected):
                passport = _Passport()

                def http(url: str, **kwargs: Any):
                    path = urllib.parse.urlsplit(url).path
                    if path == "/pass/serviceLoginAuth2" and b"captCode=" in kwargs["data"]:
                        response = ({"code": 1, "desc": "wrong password"} if expected == "LOGIN_FAILED"
                                    else {"notificationUrl": "/fe/service/identity/authStart"})
                        return 200, _headers(), _json(response)
                    if path == "/identity/list":
                        return 200, _headers(), _json({"flag": 999 if expected == "LOGIN_2FA_UNSUPPORTED" else 4})
                    if path == "/identity/auth/verifyPhone":
                        return 200, _headers(), _json({"maskedPhone": "***"})
                    if path == "/identity/auth/sendPhoneTicket":
                        return 200, _headers(), _json({"code": 1})
                    return passport.http(url, **kwargs)

                mgr = auth.PasswordLoginManager(http_fn=http, on_completed=lambda *_: self.fail("unexpected login"))
                fid = mgr.start("fixture", "fixture")["flowId"]
                with self.assertRaises(auth.MiCloudError) as err:
                    mgr.start("fixture", "fixture", flow_id=fid, captcha_code="USER")
                self.assertEqual((err.exception.code, err.exception.status), (expected, status))
                with self.assertRaises(auth.MiCloudError) as expired:
                    mgr.refresh_captcha(fid)
                self.assertEqual(expired.exception.code, "LOGIN_FLOW_NOT_FOUND")

    def test_same_flow_cannot_submit_while_challenge_refresh_is_in_flight(self) -> None:
        up = _Passport()
        mgr = self.make_manager(up)
        first = mgr.start("fixture@example.invalid", "fixture")
        up.refresh_started, up.refresh_release = threading.Event(), threading.Event()
        result: list[dict[str, Any]] = []
        worker = threading.Thread(target=lambda: result.append(mgr.refresh_captcha(first["flowId"])))
        worker.start()
        try:
            self.assertTrue(up.refresh_started.wait(2))
            with self.assertRaises(auth.MiCloudError) as err:
                mgr.start("fixture@example.invalid", "fixture", flow_id=first["flowId"], captcha_code="USER")
            self.assertEqual((err.exception.code, err.exception.status), ("LOGIN_FLOW_BUSY", 409))
            self.assertEqual(up.submit_count, 1)
        finally:
            up.refresh_release.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(result), 1)
        self.assertEqual(mgr.start("fixture@example.invalid", "fixture", flow_id=result[0]["flowId"], captcha_code="USER")["status"], "completed")
        self.assertIn("ick=next", up.submit_cookies[-1])

    def test_continuation_is_not_evicted_at_flow_capacity(self) -> None:
        up = _Passport()
        mgr = self.make_manager(up)
        first = mgr.start("one@example.invalid", "fixture")
        for i in range(xiaomi_auth.MAX_CONCURRENT_FLOWS - 1):
            mgr.start(f"fixture{i}@example.invalid", "fixture")
        self.assertEqual(len(mgr._flows), xiaomi_auth.MAX_CONCURRENT_FLOWS)
        self.assertEqual(mgr.refresh_captcha(first["flowId"])["flowId"], first["flowId"])

    def test_refresh_does_not_bypass_following_manual_two_factor_challenge(self) -> None:
        up = _Passport()
        completed: list[bool] = []

        def http(url: str, *, method: str = "GET", headers: dict[str, str] | None = None,
                 data: bytes | None = None, timeout: float = 30.0) -> tuple[int, Any, bytes]:
            path = urllib.parse.urlsplit(url).path
            form = urllib.parse.parse_qs((data or b"").decode("utf-8"))
            if path == "/pass/serviceLoginAuth2" and form.get("captCode"):
                self.assertEqual(form["captCode"], ["USER"])
                self.assertIn("ick=next", (headers or {}).get("Cookie", ""))
                return 200, _headers(), _json({"notificationUrl": "/fe/service/identity/authStart"})
            if path == "/identity/list":
                return 200, _headers(), _json({"flag": 4})
            if path == "/identity/auth/verifyPhone" and method == "GET":
                return 200, _headers(), _json({"maskedPhone": "fixture"})
            if path == "/identity/auth/sendPhoneTicket":
                return 200, _headers(), _json({"code": 0})
            if path == "/identity/auth/verifyPhone" and method == "POST":
                if form.get("ticket") != ["123456"]:
                    return 200, _headers(), _json({"code": 1})
                return 200, _headers("userId=100", "passToken=fixture"), _json({"code": 0})
            return up.http(url, method=method, headers=headers, data=data, timeout=timeout)

        mgr = auth.PasswordLoginManager(
            http_fn=http,
            on_completed=lambda *_: completed.append(True) or {"accountId": "fixture"},
        )
        challenge = mgr.start("fixture@example.invalid", "fixture")
        refreshed = mgr.refresh_captcha(challenge["flowId"])
        twofa = mgr.start("fixture@example.invalid", "fixture", flow_id=refreshed["flowId"], captcha_code="USER")
        self.assertEqual(twofa["status"], "twofa_required")
        self.assertFalse(completed)
        with self.assertRaises(auth.MiCloudError) as err:
            mgr.refresh_captcha(twofa["flowId"])
        self.assertEqual(err.exception.code, "LOGIN_FLOW_NOT_FOUND")
        self.assertEqual(up.image_count, 2)
        with self.assertRaises(auth.MiCloudError) as wrong:
            mgr.verify_2fa(twofa["flowId"], "000000")
        self.assertEqual(wrong.exception.code, "LOGIN_2FA_WRONG")
        self.assertFalse(completed)
        self.assertEqual(mgr.verify_2fa(f" {twofa['flowId']} ", "123456")["status"], "completed")
        self.assertEqual(completed, [True])

    def test_two_factor_rejects_http_refusal_and_incomplete_redirect_chain(self) -> None:
        for where, status in (
            ("verify", 401), ("verify", 403), ("redirect", 401), ("redirect", 403),
            ("redirect", 302), ("redirect", 200), ("timeout", 0), ("bad_status", 0), ("not_ready", 0),
        ):
            with self.subTest(where=where, status=status):
                up = _Passport()
                completed: list[bool] = []
                verify_calls: list[str] = []

                def http(url: str, *, method: str = "GET", headers: dict[str, str] | None = None,
                         data: bytes | None = None, timeout: float = 30.0) -> tuple[int, Any, bytes]:
                    path = urllib.parse.urlsplit(url).path
                    form = urllib.parse.parse_qs((data or b"").decode("utf-8"))
                    if path == "/pass/serviceLoginAuth2" and form.get("captCode"):
                        return 200, _headers(), _json({"notificationUrl": "/fe/service/identity/authStart"})
                    if path == "/identity/list":
                        return 200, _headers(), _json({"flag": 4})
                    if path == "/identity/auth/verifyPhone" and method == "GET":
                        return 200, _headers(), _json({"maskedPhone": "fixture"})
                    if path == "/identity/auth/sendPhoneTicket":
                        return 200, _headers(), _json({"code": 0})
                    if path == "/identity/auth/verifyPhone" and method == "POST":
                        verify_calls.append(form["trust"][0])
                        if where == "timeout":
                            raise TimeoutError("synthetic")
                        if where == "bad_status":
                            raise auth.http.client.BadStatusLine("synthetic")
                        if where == "not_ready":
                            raise auth.http.client.ResponseNotReady()
                        if where == "verify":
                            if len(verify_calls) == 1:
                                # Explicit refusal must not cause an automatic
                                # second verification changing the trust option.
                                return status, _headers(), _json({"code": 70016})
                            return 200, _headers("userId=100", "passToken=fixture"), _json({"code": 0})
                        return 200, _headers(), _json({"code": 0, "location": "https://i.mi.com/sts"})
                    if path == "/sts":
                        hdr = _headers("userId=100", "serviceToken=fixture")
                        hdr.add_header("Location", "https://i.mi.com/silentLogin")
                        return 302, hdr, b""
                    if path == "/silentLogin":
                        return status, _headers(), b""
                    return up.http(url, method=method, headers=headers, data=data, timeout=timeout)

                mgr = auth.PasswordLoginManager(
                    http_fn=http, on_completed=lambda *_: completed.append(True) or {"accountId": "fixture"}
                )
                challenge = mgr.start("fixture@example.invalid", "fixture")
                twofa = mgr.start("fixture@example.invalid", "fixture", flow_id=challenge["flowId"], captcha_code="USER")
                self.assertEqual(twofa["status"], "twofa_required")
                if status == 200:
                    self.assertEqual(mgr.verify_2fa(twofa["flowId"], "123456")["status"], "completed")
                    self.assertEqual(completed, [True])
                else:
                    with self.assertRaises(auth.MiCloudError) as err:
                        mgr.verify_2fa(twofa["flowId"], "123456")
                    expected = "LOGIN_FLOW_NOT_FOUND" if status in (401, 403) else "LOGIN_RESPONSE_INVALID"
                    self.assertEqual(err.exception.code, "NETWORK_ERROR" if where in ("timeout", "bad_status", "not_ready") else expected)
                    self.assertFalse(completed)
                    self.assertNotIn(twofa["flowId"], mgr._flows)
                self.assertEqual(verify_calls, ["true"])

    def test_refresh_api_uses_only_existing_flow_id(self) -> None:
        up = _Passport()
        mgr = self.make_manager(up)
        first = mgr.start("fixture@example.invalid", "fixture")
        # The normal API router delegates to the service's refresh method;
        # no account, password, URL, or cookie is accepted to refresh an image.
        fake_service = mock.Mock()
        fake_service.password_login_captcha_refresh.side_effect = (
            lambda body: service.MiCloudBackupService.password_login_captcha_refresh(
                mock.Mock(_password_manager=mgr), body
            )
        )
        result = mcb_app._dispatch_post(fake_service, "/api/accounts/login-password/captcha-refresh", {"flowId": first["flowId"]})
        self.assertEqual(set(result), {"flowId", "captchaDataUrl"})
        self.assertNotEqual(result["captchaDataUrl"], first["captchaDataUrl"])

    def test_two_factor_verify_does_not_duplicate_query_params_or_retry_70014(self) -> None:
        up = _Passport()
        completed: list[bool] = []
        verify_calls: list[dict[str, list[str]]] = []

        def http(url: str, *, method: str = "GET", headers: dict[str, str] | None = None,
                 data: bytes | None = None, timeout: float = 30.0) -> tuple[int, Any, bytes]:
            parsed = urllib.parse.urlsplit(url)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)
            form = urllib.parse.parse_qs((data or b"").decode("utf-8"))
            if path == "/pass/serviceLoginAuth2" and form.get("captCode"):
                return 200, _headers(), _json({"notificationUrl": "/fe/service/identity/authStart"})
            if path == "/identity/list":
                return 200, _headers(), _json({"flag": 4})
            if path == "/identity/auth/verifyPhone" and method == "GET":
                return 200, _headers(), _json({"maskedPhone": "fixture"})
            if path == "/identity/auth/sendPhoneTicket":
                return 200, _headers(), _json({"code": 0})
            if path == "/identity/auth/verifyPhone" and method == "POST":
                for dup_key in ("ticket", "_flag", "trust", "_json"):
                    self.assertNotIn(dup_key, query)
                self.assertIn("_dc", query)
                verify_calls.append(form)
                self.assertEqual(form["_flag"], ["4"])
                self.assertEqual(form["_json"], ["true"])
                self.assertEqual(form["trust"], ["true"])
                if form["ticket"] == ["000000"]:
                    return 200, _headers(), _json({"code": 70014})
                self.assertEqual(form["ticket"], ["123456"])
                return 200, _headers("userId=100", "passToken=fixture"), _json({"code": 0})
            return up.http(url, method=method, headers=headers, data=data, timeout=timeout)

        mgr = auth.PasswordLoginManager(
            http_fn=http,
            on_completed=lambda *_: completed.append(True) or {"accountId": "fixture"},
        )
        challenge = mgr.start("fixture@example.invalid", "fixture")
        twofa = mgr.start("fixture@example.invalid", "fixture", flow_id=challenge["flowId"], captcha_code="USER")
        self.assertEqual(twofa["status"], "twofa_required")

        with self.assertRaises(auth.MiCloudError) as wrong:
            mgr.verify_2fa(twofa["flowId"], "000000")
        self.assertEqual(wrong.exception.code, "LOGIN_2FA_WRONG")
        self.assertEqual(len(verify_calls), 1)
        self.assertIn(twofa["flowId"], mgr._flows)
        self.assertFalse(completed)

        self.assertEqual(mgr.verify_2fa(twofa["flowId"], "123456")["status"], "completed")
        self.assertEqual(len(verify_calls), 2)
        self.assertEqual(completed, [True])

    def test_two_factor_uses_signed_callback_and_recovers_if_downstream_sts_refuses(self) -> None:
        up = _Passport()
        captured_sessions: list[dict[str, Any]] = []
        init_queries: list[dict[str, list[str]]] = []

        def http(url: str, *, method: str = "GET", headers: dict[str, str] | None = None,
                 data: bytes | None = None, timeout: float = 30.0) -> tuple[int, Any, bytes]:
            parsed = urllib.parse.urlsplit(url)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)
            form = urllib.parse.parse_qs((data or b"").decode("utf-8"))
            if path == "/pass/serviceLogin":
                init_queries.append(query)
                return up.http(url, method=method, headers=headers, data=data, timeout=timeout)
            if path == "/pass/serviceLoginAuth2" and form.get("captCode"):
                return 200, _headers(), _json({"notificationUrl": "/fe/service/identity/authStart"})
            if path == "/identity/list":
                return 200, _headers(), _json({"flag": 4})
            if path == "/identity/auth/verifyPhone" and method == "GET":
                return 200, _headers(), _json({"maskedPhone": "fixture"})
            if path == "/identity/auth/sendPhoneTicket":
                return 200, _headers(), _json({"code": 0})
            if path == "/identity/auth/verifyPhone" and method == "POST":
                return 200, _headers(), _json({
                    "code": 0,
                    "location": "https://account.xiaomi.com/identity/result/check?flag=4",
                })
            if path == "/identity/result/check":
                hdr = _headers()
                hdr.add_header("Location", "https://account.xiaomi.com/pass/serviceLoginAuth2End")
                return 302, hdr, b""
            if path == "/pass/serviceLoginAuth2End":
                hdr = _headers("userId=100", "passToken=fresh_pt")
                hdr.add_header("Location", "https://i.mi.com/sts?ticket=unsigned")
                return 302, hdr, b""
            if path == "/sts":
                return 401, _headers("serviceToken=bad_st"), b""
            return up.http(url, method=method, headers=headers, data=data, timeout=timeout)

        mgr = auth.PasswordLoginManager(
            http_fn=http,
            on_completed=lambda sess, *_: captured_sessions.append(sess) or {"accountId": "fixture"},
        )
        challenge = mgr.start("fixture@example.invalid", "fixture")
        self.assertTrue(init_queries)
        cb_vals = init_queries[0].get("callback") or []
        self.assertEqual(len(cb_vals), 1)
        self.assertIn("https://i.mi.com/sts?sign=", cb_vals[0])
        self.assertIn("followup=https%3A%2F%2Fi.mi.com%2FsilentLogin", cb_vals[0])

        twofa = mgr.start("fixture@example.invalid", "fixture", flow_id=challenge["flowId"], captcha_code="USER")
        self.assertEqual(twofa["status"], "twofa_required")
        res = mgr.verify_2fa(twofa["flowId"], "123456")
        self.assertEqual(res["status"], "completed")
        self.assertEqual(len(captured_sessions), 1)
        self.assertEqual(captured_sessions[0]["userId"], "100")
        self.assertEqual(captured_sessions[0]["accountCookies"]["passToken"], "fresh_pt")
        self.assertEqual(captured_sessions[0]["cloudCookies"], {})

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
