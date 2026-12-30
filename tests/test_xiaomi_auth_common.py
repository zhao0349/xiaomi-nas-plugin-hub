"""Offline contracts of the shared Xiaomi account auth and diagnostic primitives."""

from __future__ import annotations

import email.message
import json
import logging
import threading
import time
import unittest
import urllib.parse
from unittest import mock

from hub.services import xiaomi_auth


ACCOUNT = "https://account.xiaomi.com"
PNG_FIXTURE = b"\x89PNG\r\n\x1a\nfixture"


def _http_reply(status: int, payload=None, *, body: bytes | None = None, content_type: str = "", cookies=()):
    headers = email.message.Message()
    if content_type:
        headers["Content-Type"] = content_type
    for cookie in cookies:
        headers.add_header("Set-Cookie", cookie)
    raw = body if body is not None else ("&&&START&&&" + json.dumps(payload or {})).encode("utf-8")
    return status, headers, raw


class XiaomiAuthDiagnosticsTests(unittest.TestCase):
    def test_public_url_policy_keeps_the_user_login_on_official_https_origins(self):
        for url, allowed in (
            ("https://account.xiaomi.com/", True), ("https://i.mi.com:443/", True),
            ("http://account.xiaomi.com/", False), ("https://example.org/", False),
            ("https://account.xiaomi.com:8443/", False),
        ):
            with self.subTest(url=url):
                self.assertEqual(xiaomi_auth.is_allowed_xiaomi_https_url(url), allowed)

    def test_non_identifying_fields_survive_but_arbitrary_facts_do_not(self):
        fields = xiaomi_auth.login_stage_fields(
            mode="password",
            stage="submit",
            http=502,
            mi_code="12",
            err_code="NETWORK_ERROR",
            outcome="failed",
            captcha_present=True,
            ignored_fact="fixture-data",
            reused_flow="fixture-data",
        )
        self.assertEqual(fields, {
            "mode": "password",
            "stage": "submit",
            "outcome": "failed",
            "http_status": 502,
            "mi_code": 12,
            "err_code": "NETWORK_ERROR",
            "server_clock_delta_sec": None,
            "captcha_present": True,
        })

    def test_poll_reports_changes_not_repeated_waits_and_restarts_per_flow(self):
        events = []

        def emit(**data):
            events.append((data["outcome"], data["identity_present"]))

        poll = xiaomi_auth.log_poll_changes(emit)
        poll("waiting", mi_code="70016", identity_present=False)
        poll("waiting", mi_code=70016, headers={"Date": "later"}, identity_present=False)
        poll("waiting", mi_code=70016, identity_present=True)
        poll("ok", mi_code=0, identity_present=True)
        xiaomi_auth.log_poll_changes(emit)("ok", mi_code=0, identity_present=True)
        self.assertEqual(events, [("waiting", False), ("waiting", True), ("ok", True), ("ok", True)])

    def test_unrecognized_categories_do_not_escape_diagnostics(self):
        fields = xiaomi_auth.login_stage_fields(
            mode="fixture-data",
            stage="submit",
            http=True,
            mi_code="fixture-data",
            err_code="fixture-data",
            outcome="fixture-data",
            headers={"Date": "invalid"},
        )
        self.assertEqual(fields, {
            "mode": "unknown",
            "stage": "submit",
            "outcome": None,
            "http_status": None,
            "mi_code": None,
            "err_code": "OTHER_ERROR",
            "server_clock_delta_sec": None,
        })
        self.assertIsNone(xiaomi_auth.login_stage_fields(mode="password", stage="fixture-data"))


class XiaomiAuthSharedFlowTests(unittest.TestCase):
    def test_parameterized_qr_login_omits_json_on_login_url_and_supports_link_fallback(self):
        calls: list[str] = []
        completed: list[tuple[dict, str | None]] = []

        def fake_http(url: str, **_kwargs):
            calls.append(url)
            if "/pass/serviceLogin" in url:
                return _http_reply(200, {"qs": "q", "callback": "cb", "_sign": "sg", "serviceParam": "sp"})
            if "/longPolling/loginUrl" in url:
                return _http_reply(200, {
                    "code": 0,
                    "qr": f"{ACCOUNT}/qr.png",
                    "lp": f"{ACCOUNT}/poll",
                    "loginUrl": f"{ACCOUNT}/fe/service/login?ticket=demo",
                    "timeout": 120,
                })
            if url.endswith("/qr.png"):
                return _http_reply(200, body=b"not-an-image", content_type="text/html")
            if url.endswith("/poll"):
                return _http_reply(200, {"code": 0, "userId": "123456", "cUserId": "cuid", "passToken": "pt_demo"})
            self.fail(f"unexpected URL: {url}")

        mgr = xiaomi_auth.QrLoginManager(
            sid="mijia",
            allow_link_only=True,
            qr_size=240,
            default_origin="",
            thread_prefix="sl-qr",
            poll_interval_sec=0.05,
            http_fn=fake_http,
            on_completed=lambda session, rid: (completed.append((session, rid)) or {"id": session["userId"]}),
        )
        try:
            started = mgr.start()
            self.assertEqual(started["qrDataUrl"], "")
            self.assertEqual(started["loginUrl"], f"{ACCOUNT}/fe/service/login?ticket=demo")
            self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(calls[0]).query)["sid"], ["mijia"])
            lp_query = urllib.parse.parse_qs(urllib.parse.urlsplit(calls[1]).query)
            self.assertEqual(lp_query["sid"], ["mijia"])
            self.assertEqual(lp_query["_qrsize"], ["240"])
            self.assertNotIn("_json", lp_query)

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                detail = mgr.status_detail(started["flowId"])
                if detail["status"] == "completed":
                    break
                time.sleep(0.02)
            self.assertEqual(detail["status"], "completed")
            self.assertEqual(completed[0][0]["origin"], "")
            self.assertEqual(completed[0][0]["accountCookies"]["passToken"], "pt_demo")
            self.assertEqual(completed[0][0]["accountCookies"]["cUserId"], "cuid")
        finally:
            mgr.close()

    def test_parameterized_qr_cancel_prevents_on_completed_and_rejects_untrusted_login_url(self):
        called = threading.Event()
        gate = threading.Event()

        def fake_http(url: str, **_kwargs):
            if "/pass/serviceLogin" in url:
                return _http_reply(200, {"qs": "q", "callback": "cb", "_sign": "sg"})
            if "/longPolling/loginUrl" in url:
                return _http_reply(200, {
                    "code": 0,
                    "qr": f"{ACCOUNT}/qr.png",
                    "lp": f"{ACCOUNT}/poll",
                    "loginUrl": "https://untrusted.invalid/login",
                })
            if url.endswith("/qr.png"):
                return _http_reply(200, body=PNG_FIXTURE, content_type="image/png")
            if url.endswith("/poll"):
                gate.wait(2.0)
                return _http_reply(200, {"code": 0, "userId": "123456", "passToken": "pt_demo"})
            self.fail(f"unexpected URL: {url}")

        mgr = xiaomi_auth.QrLoginManager(
            sid="mijia",
            allow_link_only=True,
            http_fn=fake_http,
            poll_interval_sec=0.05,
            on_completed=lambda *_: (called.set() or {}),
        )
        try:
            started = mgr.start()
            self.assertEqual(started["loginUrl"], "")
            self.assertTrue(started["qrDataUrl"].startswith("data:image/png;base64,"))
            mgr.cancel(started["flowId"])
            gate.set()
            time.sleep(0.1)
            self.assertFalse(called.is_set())
            self.assertEqual(mgr.status_detail(started["flowId"])["status"], "cancelled")
        finally:
            gate.set()
            mgr.close()

    def test_parameterized_password_manager_uses_custom_sid_and_requires_pass_token(self):
        urls: list[str] = []
        posted: list[dict[str, list[str]]] = []
        captured: list[dict] = []

        def fake_http(url: str, *, method: str = "GET", data: bytes | None = None, **_kwargs):
            urls.append(url)
            if "/pass/serviceLogin?" in url:
                return _http_reply(200, {"sid": "mijia", "_sign": "sg", "callback": "https://account.xiaomi.com/cb", "qs": "qs"})
            if "/pass/serviceLoginAuth2" in url and method == "POST":
                posted.append(urllib.parse.parse_qs((data or b"").decode("utf-8")))
                return _http_reply(200, {"code": 0, "userId": "123456", "cUserId": "c1", "passToken": "pt_ok"})
            self.fail(f"unexpected request: {method} {url}")

        mgr = xiaomi_auth.PasswordLoginManager(
            sid="mijia",
            require_pass_token=True,
            default_origin="",
            service_login_query="",
            http_fn=fake_http,
            on_completed=lambda session, _rid: (captured.append(session) or {"id": session["userId"]}),
        )
        result = mgr.start("demo_user", "demo_pass")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(urls[0]).query)["sid"], ["mijia"])
        self.assertNotIn("callback", urllib.parse.parse_qs(urllib.parse.urlsplit(urls[0]).query))
        self.assertEqual(posted[0]["sid"], ["mijia"])
        self.assertEqual(captured[0]["origin"], "")
        self.assertEqual(captured[0]["accountCookies"]["passToken"], "pt_ok")

        # Missing passToken must fail when require_pass_token=True.
        def no_pass_http(url: str, *, method: str = "GET", **_kwargs):
            if "/pass/serviceLogin?" in url:
                return _http_reply(200, {"sid": "mijia", "_sign": "sg", "callback": "cb", "qs": "qs"})
            return _http_reply(200, {"code": 0, "userId": "123456"})

        strict_mgr = xiaomi_auth.PasswordLoginManager(
            sid="mijia", require_pass_token=True, http_fn=no_pass_http, on_completed=lambda *_: {}
        )
        with self.assertRaises(xiaomi_auth.XiaomiAuthError) as exc:
            strict_mgr.start("demo_user", "demo_pass")
        self.assertEqual(exc.exception.code, "LOGIN_INCOMPLETE")

    def test_parse_curl_or_manual_credentials_require_pass_token_toggle(self):
        parsed = xiaomi_auth.parse_curl_or_manual_credentials(
            {
                "curlText": "curl 'https://account.xiaomi.com/pass/serviceLogin' -H 'Cookie: userId=123456; cUserId=cid; passToken=pt_tok; deviceId=dev1'"
            },
            require_pass_token=True,
        )
        self.assertEqual(parsed["userId"], "123456")
        self.assertEqual(parsed["cUserId"], "cid")
        self.assertEqual(parsed["deviceId"], "dev1")
        self.assertEqual(parsed["accountCookies"]["passToken"], "pt_tok")
        self.assertEqual(parsed["origin"], "")

        with self.assertRaises(xiaomi_auth.XiaomiAuthError) as exc:
            xiaomi_auth.parse_curl_or_manual_credentials(
                {"userId": "123456", "serviceToken": "st_only"},
                require_pass_token=True,
            )
        self.assertEqual(exc.exception.code, "CREDENTIALS_INVALID")

        ok_service_only = xiaomi_auth.parse_curl_or_manual_credentials(
            {"userId": "123456", "serviceToken": "st_only"},
            require_pass_token=False,
            default_origin="https://i.mi.com",
        )
        self.assertEqual(ok_service_only["origin"], "https://i.mi.com")
        self.assertEqual(ok_service_only["cloudCookies"]["serviceToken"], "st_only")

    def test_log_login_stage_redacts_secrets_and_urls(self):
        fake_logger = logging.getLogger("test.xiaomi.auth.redaction")
        mock_utils = mock.Mock()
        with mock.patch.object(xiaomi_auth, "_auth_log_utils", mock_utils):
            xiaomi_auth.log_login_stage(
                fake_logger,
                mode="password",
                stage="submit",
                http=200,
                outcome="failed",
                err_code="QR_EXCHANGE",
                passToken="SECRET_TOKEN",
                password="SECRET_PASSWORD",
                location="https://account.xiaomi.com/secret",
            )
        mock_utils.log_event.assert_called_once()
        payload = json.dumps(mock_utils.log_event.call_args.kwargs, ensure_ascii=False)
        for secret in ("SECRET_TOKEN", "SECRET_PASSWORD", "https://account.xiaomi.com/secret"):
            self.assertNotIn(secret, payload)
        self.assertEqual(mock_utils.log_event.call_args.kwargs["err_code"], "QR_EXCHANGE")


if __name__ == "__main__":
    unittest.main()
