"""Offline QR and common-check regressions; no live credentials or transport."""
from __future__ import annotations

import email.message
import http.client
import json
import logging
import threading
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import test_micloudbackup_backend as fixture


auth = fixture.auth
ACCOUNT = "https://account.xiaomi.com"
ORIGIN = "https://i.mi.com"
REGION = "https://us.i.mi.com"


def response(status: int, payload=None, *, content_type: str | None = None, body: bytes | None = None,
             cookies=(), location: str = ""):
    headers = email.message.Message()
    if content_type:
        headers["Content-Type"] = content_type
    for cookie in cookies:
        headers.add_header("Set-Cookie", cookie)
    if location:
        headers["Location"] = location
    raw = body if body is not None else json.dumps(payload or {}).encode()
    return status, headers, raw


class QrLoginTest(unittest.TestCase):
    def test_init_http_refusal_and_missing_or_invalid_image_never_start_poll(self):
        for failure in ("init401", "qr403", "image401", "image_invalid", "image_empty",
                        "short_init", "short_qr_url", "short_image", "bad_init", "bad_qr_url", "bad_image"):
            with self.subTest(failure=failure):
                calls = []
                short_at = {"init": "/pass/serviceLogin", "qr_url": "/longPolling/loginUrl",
                            "image": "/image"}.get(failure.removeprefix("short_").removeprefix("bad_"))

                def request(url, **_kwargs):
                    calls.append(url)
                    if short_at and short_at in url:
                        if failure.startswith("bad_"):
                            raise http.client.BadStatusLine("synthetic")
                        raise http.client.IncompleteRead(b"partial")
                    if "/pass/serviceLogin" in url:
                        return response(401 if failure == "init401" else 200,
                                        {"qs": "fixture", "callback": "fixture", "_sign": "fixture"})
                    if "/longPolling/loginUrl" in url:
                        return response(403 if failure == "qr403" else 200,
                                        {"code": 0, "qr": ACCOUNT + "/image", "lp": ACCOUNT + "/poll"})
                    if url.endswith("/image"):
                        return response(401 if failure == "image401" else 200, content_type="image/png",
                                        body={"image_invalid": b"html", "image_empty": b""}.get(failure, b"\x89PNG\r\n\x1a\nfixture"))
                    self.fail("an unsuccessful initialization must not start a poll")

                manager = auth.QrLoginManager(on_completed=lambda *_: self.fail("unexpected login"), http_fn=request)
                with mock.patch.object(threading.Thread, "start") as start:
                    with self.assertRaises(auth.MiCloudError) as exc:
                        manager.start()
                expected = "NETWORK_ERROR" if failure in ("short_init", "short_qr_url", "bad_init", "bad_qr_url") else "QR_INIT_FAILED"
                self.assertEqual((exc.exception.code, exc.exception.status), (expected, 502))
                self.assertFalse(manager._flows)
                start.assert_not_called()
                self.assertFalse(any(url.endswith("/poll") for url in calls))

    def poll(self, events, *, timepoints=None):
        results = []
        calls = []
        events = iter(events)

        def http(url, **_kwargs):
            calls.append(url)
            event = next(events)
            if isinstance(event, Exception):
                raise event
            status, payload = event
            return response(status, payload)

        manager = auth.QrLoginManager(
            on_completed=lambda session, _: (results.append(session) or {"accountId": "fixture"}),
            http_fn=http, poll_interval_sec=0.05,
        )
        cancelled = threading.Event()
        flow = {"flowId": "fixture", "status": "waiting", "error": None, "account": None, "cancel": cancelled}
        manager._flows["fixture"] = flow
        if timepoints is None:
            manager._poll_loop("fixture", ACCOUNT + "/poll", {}, "fixture_device", 300, cancelled, None)
        else:
            with mock.patch.object(auth.time, "monotonic", side_effect=timepoints):
                manager._poll_loop("fixture", ACCOUNT + "/poll", {}, "fixture_device", 1, cancelled, None)
        return manager.status("fixture"), results, calls

    def test_refused_poll_is_terminal_and_never_accepts_body_credentials(self):
        for status in (401, 403, 429):
            with self.subTest(status=status):
                flow, completed, calls = self.poll([(status, {"userId": "100", "passToken": "fixture"})])
                self.assertEqual(flow["status"], "error")
                self.assertIn(f"HTTP {status}", flow["error"])
                self.assertFalse(completed)
                self.assertEqual(len(calls), 1)

    def test_waiting_scanned_and_expired_are_distinct(self):
        for expired_code in (70008, 70024, 70031):
            with self.subTest(expired_code=expired_code):
                flow, completed, calls = self.poll([(200, {"code": 70016}), (200, {"code": 70002}),
                                                   (200, {"code": expired_code})])
                self.assertEqual(flow["status"], "expired")
                self.assertIn("过期", flow["error"])
                self.assertFalse(completed)
                self.assertEqual(len(calls), 3)
        flow, completed, _ = self.poll([(503, {})], timepoints=[0, 0, 12])
        self.assertEqual(flow["status"], "error")
        self.assertIn("HTTP 503", flow["error"])
        self.assertFalse(completed)
        flow, completed, _ = self.poll([TimeoutError()], timepoints=[0, 0, 12])
        self.assertEqual(flow["status"], "expired")
        self.assertIn("超时", flow["error"])
        self.assertFalse(completed)
        flow, completed, _ = self.poll([(503, {}), TimeoutError(), TimeoutError()],
                                       timepoints=[0, 0, 1, 2, 12])
        self.assertEqual(flow["status"], "expired")
        self.assertIn("超时", flow["error"])
        self.assertFalse(completed)
        flow, completed, _ = self.poll([(503, {}), TimeoutError(), (503, {})],
                                       timepoints=[0, 0, 1, 2, 12])
        self.assertEqual(flow["status"], "error")
        self.assertIn("HTTP 503", flow["error"])
        self.assertFalse(completed)
        for disconnect in (http.client.IncompleteRead(b"", 24), http.client.BadStatusLine("synthetic"), http.client.ResponseNotReady()):
            flow, completed, _ = self.poll([disconnect])
            self.assertEqual(flow["status"], "error")
            self.assertIn("连接中断", flow["error"])
            self.assertFalse(completed)

    def test_confirmation_uses_only_existing_explicit_accepted_flow(self):
        flow, completed, calls = self.poll([(200, {"code": 70002}), (200, {"code": 0, "userId": "100",
                                                                        "passToken": "fixture", "location": ORIGIN + "/fixture"})])
        self.assertEqual(flow["status"], "completed")
        self.assertEqual(len(completed), 1)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(url.endswith("/poll") for url in calls))
        for payload in (
            {"code": 90001, "userId": "100", "passToken": "fixture"},
            {"code": 0, "userId": "100", "passToken": "fixture", "notificationUrl": ACCOUNT + "/fixture"},
            {"code": "invalid"},
        ):
            flow, completed, calls = self.poll([(200, payload)])
            self.assertEqual(flow["status"], "error")
            self.assertFalse(completed)
            self.assertEqual(len(calls), 1)

    def test_qr_cookie_clears_follow_same_scope_through_init_and_poll(self):
        waiting = {"code": 70016}
        replies = [
            response(200, {"qs": "fixture", "callback": "fixture", "_sign": "fixture"},
                     cookies=["ick=init; Path=/", "unchanged=fixture; Path=/",
                              "domainCookie=fixture; Domain=account.xiaomi.com; Path=/"]),
            response(200, {"code": 0, "qr": ACCOUNT + "/image", "lp": "https://cn.account.xiaomi.com/poll"},
                     cookies=["ick=; Max-Age=0; Path=/"]),
            response(200, content_type="image/png", body=b"\x89PNG\r\n\x1a\nfixture"),
            response(200, waiting, cookies=["passToken=provisional; Path=/", "rotating=old; Path=/"]),
            # A failed response must not change the live QR flow's cookie state.
            response(503, cookies=["rotating=; Max-Age=0; Path=/"]),
            response(200, waiting, cookies=["passToken=EXPIRED; Path=/", "unchanged=; Max-Age=0; Path=/",
                                            "domainCookie=; Max-Age=0; Domain=account.xiaomi.com; Path=/",
                                            "rotating=; Max-Age=0; Path=/different"]),
            response(200, waiting, cookies=["rotating=; Max-Age=0; Path=/", "rotating=new; Path=/"]),
            response(200, {"code": 0, "userId": "100", "location": ORIGIN + "/fixture"}),
        ]
        http = mock.Mock(side_effect=replies)
        completed = mock.Mock()
        manager = auth.QrLoginManager(on_completed=completed, http_fn=http, poll_interval_sec=0.05)
        with mock.patch.object(threading.Thread, "start", lambda worker: worker.run()):
            flow = manager.start()
        cookies = [call.kwargs["headers"].get("Cookie", "") for call in http.call_args_list]
        self.assertIn("ick=init", cookies[1])
        self.assertNotIn("ick=", cookies[2])
        self.assertIn("passToken=provisional", cookies[4])
        self.assertIn("rotating=old", cookies[5])
        self.assertNotIn("passToken=", cookies[6])
        self.assertNotIn("domainCookie=", cookies[6])
        self.assertIn("unchanged=fixture", cookies[6])
        self.assertIn("rotating=old", cookies[6])
        self.assertIn("rotating=new", cookies[7])
        self.assertEqual(manager.status(flow["flowId"])["status"], "error")
        completed.assert_not_called()


class RenewalFailureTest(unittest.TestCase):
    def client(self, replies):
        session = {"userId": "100", "accountCookies": {"passToken": "fixture"},
                   "cloudCookies": {"serviceToken": "previous"}}
        return auth.MiCloudClient(session, http_fn=mock.Mock(side_effect=replies))

    def test_temporary_http_errors_and_invalid_api_response_do_not_expire_account(self):
        for status in (408, 429, 503):
            with self.subTest(status=status):
                # In particular, the final API hop can fail without ever setting a token.
                client = self.client([response(200), response(200, {"data": {"loginUrl": ORIGIN + "/sts"}}),
                                      response(status)])
                self.assertEqual(client.silent_renew()["kind"], "network_error")
                self.assertEqual(client.silent_renew()["kind"], "network_error")  # cooldown
        for body in (b"null", b"[]", b'{"data":"busy"}', b'{"data":null}', b"<html>"):
            with self.subTest(body=body):
                client = self.client([response(200), response(200, body=body)])
                self.assertEqual(client.silent_renew()["kind"], "network_error")
        client = self.client([http.client.BadStatusLine("synthetic"), http.client.ResponseNotReady()])
        self.assertEqual(client.silent_renew()["kind"], "network_error")
        client = self.client([response(503), response(403)])
        self.assertEqual(client.silent_renew()["kind"], "auth_expired")

    def test_only_initial_pc_refusal_can_try_the_existing_api_strategy(self):
        api_entry = response(200, {"data": {"loginUrl": ORIGIN + "/sts"}})
        api_success = response(200, cookies=["serviceToken=from_api; Path=/"])
        for denial in (401, 403):
            client = self.client([response(denial), api_entry, api_success])
            client._on_session_change = mock.Mock()
            self.assertEqual(client.silent_renew(), {"ok": True, "mode": "api"})
            self.assertEqual(client._http_fn.call_count, 3)
            self.assertEqual(client.session_snapshot()["cloudCookies"]["serviceToken"], "from_api")
            client._on_session_change.assert_called_once()
            client = self.client([response(denial), response(403)])
            client._on_session_change = mock.Mock()
            self.assertEqual(client.silent_renew()["kind"], "auth_expired")
            self.assertEqual(client._http_fn.call_count, 2)
            self.assertEqual(client.session_snapshot()["cloudCookies"]["serviceToken"], "previous")
            client._on_session_change.assert_not_called()
        for replies, kind in (
            ([response(429)], "network_error"),
            ([response(302, location=ORIGIN + "/sts"), response(403)], "auth_expired"),
            ([response(403, cookies=["serviceToken=partial; Path=/"])], "auth_expired"),
            ([response(302, location=ORIGIN + "/sts")] * auth.MAX_REDIRECTS, "network_error"),
        ):
            with self.subTest(kind=kind, hops=len(replies)):
                client = self.client(replies)
                client._on_session_change = mock.Mock()
                self.assertEqual(client.silent_renew()["kind"], kind)
                self.assertEqual(client._http_fn.call_count, len(replies))
                self.assertEqual(client.session_snapshot()["cloudCookies"]["serviceToken"], "previous")
                client._on_session_change.assert_not_called()

    def test_failed_renewal_reaches_get_post_and_regional_check(self):
        for operation in ("get", "post", "region"):
            replies = ([response(200, {"code": 308, "data": {"redirectUrl": REGION}})]
                       if operation == "region" else [])
            client = self.client([*replies, response(401), response(503), response(503)])
            with self.subTest(operation=operation), self.assertRaises(auth.MiCloudError) as caught:
                if operation == "get":
                    fixture.gallery.fetch_profile_and_quota(client)
                elif operation == "post":
                    client.post_form_json("/fixture", {})
                else:
                    client.common_check()
            self.assertEqual((caught.exception.code, caught.exception.status), ("NETWORK_ERROR", 502))

    def test_incomplete_cloud_response_is_network_error_without_retry(self):
        for method, args in (("get_json", ("/fixture",)), ("post_form_json", ("/fixture", {}))):
            with self.subTest(method=method):
                client = self.client([http.client.IncompleteRead(b"partial")])
                with self.assertRaises(auth.MiCloudError) as caught:
                    getattr(client, method)(*args)
                self.assertEqual((caught.exception.code, caught.exception.status), ("NETWORK_ERROR", 502))
                self.assertEqual(client._http_fn.call_count, 1)

    def test_account_rotation_only_persists_uncancelled_token(self):
        issued = "passToken=rotated; Path=/"
        clear = "passToken=; Max-Age=0; Path=/"
        for updates, expected in (
            ([issued, clear], "fixture"), ([clear, issued], "rotated"), ([clear], "fixture"),
            ([issued, clear + "elsewhere"], "rotated"),
            ([issued, clear + "; Domain=xiaomi.com"], "rotated"),
        ):
            with self.subTest(updates=updates):
                client = self.client([response(302, cookies=updates, location=ORIGIN + "/sts"),
                                      response(200, cookies=["serviceToken=fresh; Path=/"])])
                client._on_session_change = mock.Mock()
                self.assertTrue(client.silent_renew()["ok"])
                saved, = client._on_session_change.call_args.args
                self.assertEqual(saved["accountCookies"]["passToken"], expected)
                self.assertEqual(saved["cloudCookies"]["serviceToken"], "fresh")

    def test_only_matching_last_cloud_cookie_clear_invalidates_new_token(self):
        def redirect(url, cookie=None):
            status, headers, body = response(302)
            headers["Location"] = url
            if cookie:
                headers["Set-Cookie"] = cookie
            return status, headers, body

        for origin, path, replacement, expected in (
            (ORIGIN, "/", False, None), (ORIGIN, "/", True, "replacement"),
            (ORIGIN, "/different", False, "provisional"), (REGION, "/", False, "provisional"),
        ):
            with self.subTest(origin=origin, path=path, replacement=replacement):
                last = response(200)
                last[1]["Set-Cookie"] = f"serviceToken=; Max-Age=0; Path={path}"
                if replacement:
                    last[1]["Set-Cookie"] = "serviceToken=replacement; Path=/"
                client = self.client([redirect(ORIGIN + "/sts"),
                                      redirect(origin + "/end", "serviceToken=provisional; Path=/"),
                                      last, response(403)])
                self.assertEqual(client.silent_renew()["ok"], bool(expected))
                self.assertEqual(client.session_snapshot()["cloudCookies"]["serviceToken"], expected or "previous")

    def test_finalize_distinguishes_unavailable_service_from_rejected_login(self):
        for cloud_token, replies, code in (
            ("", [response(503), response(503)], "NETWORK_ERROR"),
            ("", [response(403), response(403)], "AUTH_RENEW_FAILED"),
            ("fixture", [response(429)], "NETWORK_ERROR"),
            ("fixture", [response(403)], "AUTH_CHECK_FAILED"),
            ("fixture", [response(200, {"code": 308, "data": {"redirectUrl": REGION}}),
                         response(401), response(503), response(503)], "NETWORK_ERROR"),
        ):
            with self.subTest(token=bool(cloud_token), code=code), tempfile.TemporaryDirectory() as tmp:
                sandbox = fixture.DataPoolSandbox(Path(tmp) / "pool0", "u10001", require_mount=False)
                logger = logging.getLogger(__name__)
                service = fixture.service.MiCloudBackupService(Path(tmp) / "state", sandbox, logger=logger,
                    client_factory=lambda s, cb: auth.MiCloudClient(s, http_fn=mock.Mock(side_effect=replies)),
                    start_scheduler=False)
                try:
                    with self.assertLogs(logger) as logs, self.assertRaises(auth.MiCloudError) as error:
                        service.import_credentials({"userId": "10001", "passToken": "fixture",
                                                    "serviceToken": cloud_token})
                    stage = "cloud_check" if cloud_token else "cloud_renew"
                    self.assertTrue(any(f"stage={stage}" in line and f"err_code={code}" in line for line in logs.output))
                    self.assertEqual(error.exception.code, code)
                    self.assertFalse(service._accounts_meta)
                finally:
                    service.close()


class CommonCheckTest(unittest.TestCase):
    def check(self, responses, *, renewal_ok=True):
        calls = []
        events = iter(responses)

        def http(url, **_kwargs):
            calls.append(url)
            status, payload = next(events)
            return response(status, payload)

        client = auth.MiCloudClient(
            {"origin": ORIGIN, "userId": "100", "accountCookies": {"passToken": "fixture"},
             "cloudCookies": {"serviceToken": "fixture"}}, http_fn=http,
        )
        with mock.patch.object(client, "silent_renew", return_value={"ok": renewal_ok}) as renewal:
            result = client.common_check()
        return result, calls, renewal.call_count, client.session_snapshot()["origin"]

    def test_regional_check_applies_existing_single_renewal(self):
        redirect = {"code": 308, "data": {"redirectUrl": REGION + "/"}}
        result, calls, renews, origin = self.check([(200, redirect), (401, {}), (200, {"code": 0})])
        self.assertEqual(result["code"], 0)
        self.assertEqual(calls, [ORIGIN + "/common/check", REGION + "/common/check", REGION + "/common/check"])
        self.assertEqual(renews, 1)
        self.assertEqual(origin, REGION)
        result, calls, renews, _ = self.check([(401, {}), (200, redirect), (401, {})])
        self.assertEqual(result["http"], 401)
        self.assertEqual(len(calls), 3)
        self.assertEqual(renews, 1)

    def test_region_refusals_and_untrusted_redirects_stop(self):
        redirect = {"code": 308, "data": {"redirectUrl": REGION + "/"}}
        result, calls, renews, _ = self.check([(200, redirect), (403, {})])
        self.assertEqual(result["http"], 403)
        self.assertEqual(renews, 0)
        self.assertEqual(len(calls), 2)
        result, calls, renews, origin = self.check([(403, redirect)])
        self.assertEqual(result["http"], 403)
        self.assertEqual(calls, [ORIGIN + "/common/check"])
        self.assertEqual(renews, 0)
        self.assertEqual(origin, ORIGIN)
        for url in ("http://us.i.mi.com/", "https://example.invalid/", "https://us.i.mi.com:8443/"):
            with self.subTest(url=url):
                result, calls, renews, origin = self.check([(200, {"code": 308, "data": {"redirectUrl": url}})])
                self.assertEqual(result["code"], 308)
                self.assertEqual(len(calls), 1)
                self.assertEqual(renews, 0)
                self.assertEqual(origin, ORIGIN)


if __name__ == "__main__":
    unittest.main()
