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
        for i in range(auth.MAX_CONCURRENT_FLOWS - 1):
            mgr.start(f"fixture{i}@example.invalid", "fixture")
        self.assertEqual(len(mgr._flows), auth.MAX_CONCURRENT_FLOWS)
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


if __name__ == "__main__":
    unittest.main()
