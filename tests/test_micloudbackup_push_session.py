"""Offline device-push, account endpoint and QR continuation regressions."""
from __future__ import annotations

import http.client
import threading
import time
import unittest
from unittest import mock
from urllib.parse import urlsplit

from shared.plugin_families.xiaomi_account import twofa
from tests.test_micloudbackup_backend import auth
from tests.test_micloudbackup_captcha_refresh import _headers, _json


class PushPassport:
    def __init__(self):
        self.notification = "/fe/service/identity/authStart"
        self.push_url = "/identity/auth/pushStart"
        self.lp = "https://lp.account.xiaomi.com/identity/lp"
        self.flags = [33554432, 4]
        self.send_reply = (200, b"")
        self.poll_reply = (200, _json({"code": 70016}))
        self.verify_reply = (200, _json({"code": 70014}))
        self.polls = 0
        self.poll_cookies = []
        self.send_cookies = []
        self.urls = []
        self.second_poll = threading.Event()
        self.release_poll = threading.Event()
        self.hold_first_poll = False
        self.first_poll = threading.Event()
        self.phone_sent = threading.Event()
        self.confirm_posts = 0

    def http(self, url, *, method="GET", headers=None, **kwargs):
        self.urls.append(url)
        parsed = urlsplit(url)
        path = parsed.path
        cookie = (headers or {}).get("Cookie", "")
        if path == "/pass/serviceLogin":
            return 200, _headers(), _json({"sid": "i.mi.com", "callback": "fixture", "_sign": "s", "qs": "q"})
        if path == "/pass/serviceLoginAuth2":
            return 200, _headers(), _json({"notificationUrl": self.notification})
        if path == "/identity/list":
            return 200, _headers("stage=identity"), _json({"code": 2, "options": self.flags})
        if path == "/identity/auth/deviceAuth" and method == "GET":
            return 200, _headers(), _json({"code": 0, "type": "push", "pushUrl": self.push_url, "lp": self.lp})
        if path == "/identity/auth/verifyPhone":
            return 200, _headers(), _json({"code": 0, "maskedPhone": "***"})
        if path == "/identity/auth/pushStart":
            status, body = self.send_reply
            return status, _headers("stage=activation"), body
        if path == "/identity/lp":
            self.polls += 1
            self.poll_cookies.append(cookie)
            if self.polls == 1 and self.hold_first_poll:
                self.first_poll.set()
                if not self.release_poll.wait(3):
                    raise TimeoutError()
            if self.polls == 2:
                self.second_poll.set()
                if not self.release_poll.wait(3):
                    raise TimeoutError()
                return 200, _headers("stage=late"), _json({"code": 70016})
            if isinstance(self.poll_reply, Exception):
                raise self.poll_reply
            status, body = self.poll_reply
            return status, _headers("stage=polled"), body
        if path == "/identity/auth/deviceAuth" and method == "POST":
            self.confirm_posts += 1
            if isinstance(self.verify_reply, Exception):
                raise self.verify_reply
            status, body = self.verify_reply
            return status, _headers("stage=confirmed"), body
        if path == "/identity/auth/sendPhoneTicket":
            self.send_cookies.append(cookie)
            self.phone_sent.set()
            return 200, _headers("stage=phone"), _json({"code": 0})
        raise AssertionError("unexpected fixture route")


class PushSessionTest(unittest.TestCase):
    def manager(self, passport):
        mgr = auth.PasswordLoginManager(http_fn=passport.http, on_completed=lambda *_: self.fail("unexpected completion"))
        self.addCleanup(mgr.close)
        self.addCleanup(passport.release_poll.set)
        return mgr

    def open_push(self, passport):
        mgr = self.manager(passport)
        flow_id = mgr.start("fixture@example.invalid", "fixture")["flowId"]
        mgr.select_2fa_channel(flow_id, "device_push")
        return mgr, flow_id

    def wait_error(self, mgr, fid):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            state = mgr.twofa_status(fid)
            if state["status"] == "error":
                return state
            threading.Event().wait(0.01)
        self.fail("push did not report the terminal error")

    def test_waiting_poll_updates_active_session_before_switch(self):
        passport = PushPassport()
        mgr, fid = self.open_push(passport)
        self.assertTrue(passport.second_poll.wait(2))
        worker = next(t for t in threading.enumerate() if t.name == f"mcb-2fa-{fid[:8]}")
        self.assertIn("stage=activation", passport.poll_cookies[0])
        self.assertIn("stage=polled", passport.poll_cookies[1])
        selection, results, errors = self.select_phone_async(mgr, fid)
        self.assertFalse(passport.phone_sent.wait(0.05))
        passport.release_poll.set()
        selection.join(2)
        self.assertFalse(selection.is_alive())
        self.assertFalse(errors)
        self.assertEqual(results[0]["channel"], "phone")
        # The second accepted response supersedes the already-published first.
        self.assertIn("stage=late", passport.send_cookies[-1])
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(mgr._flows[fid]["ac"]["stage"], "phone")

    def select_phone_async(self, mgr, fid):
        claimed = threading.Event()
        results, errors = [], []
        original = mgr._claim_flow

        def claim(*args, **kwargs):
            flow = original(*args, **kwargs)
            claimed.set()
            return flow

        def choose():
            try:
                results.append(mgr.select_2fa_channel(fid, "phone"))
            except Exception as exc:
                errors.append(exc)

        claim_patch = mock.patch.object(mgr, "_claim_flow", side_effect=claim)
        claim_patch.start()
        self.addCleanup(claim_patch.stop)
        worker = threading.Thread(target=choose, daemon=True)
        worker.start()
        self.assertTrue(claimed.wait(1))
        return worker, results, errors

    def test_switch_consumes_current_poll_response_before_next_identity_request(self):
        # This deliberately holds the *first* poll in flight when selection
        # claims the flow, rather than waiting for a prior response to be saved.
        for body in (_json({"code": 70016}), _json({"code": 0, "confirmResult": "fixture"})):
            with self.subTest(body=body):
                passport = PushPassport()
                passport.hold_first_poll = True
                passport.poll_reply = (200, body)
                mgr, fid = self.open_push(passport)
                self.assertTrue(passport.first_poll.wait(1))
                old_worker = next(t for t in threading.enumerate() if t.name == f"mcb-2fa-{fid[:8]}")
                selection, results, errors = self.select_phone_async(mgr, fid)
                self.assertFalse(passport.phone_sent.wait(0.05))
                passport.release_poll.set()
                selection.join(2)
                old_worker.join(2)
                self.assertFalse(selection.is_alive())
                self.assertFalse(old_worker.is_alive())
                self.assertFalse(errors)
                self.assertEqual(results[0]["channel"], "phone")
                self.assertIn("stage=polled", passport.send_cookies[-1])
                # A late confirmation must not also submit the old factor.
                self.assertEqual(passport.confirm_posts, 0)

    def test_switch_wait_is_bounded_and_user_can_retry_after_current_response(self):
        passport = PushPassport()
        passport.hold_first_poll = True
        mgr, fid = self.open_push(passport)
        self.assertTrue(passport.first_poll.wait(1))
        old_worker = next(t for t in threading.enumerate() if t.name == f"mcb-2fa-{fid[:8]}")
        with mock.patch.object(twofa, "_TWOFA_PUSH_SWITCH_WAIT_SEC", 0.1):
            start = time.monotonic()
            selection, results, errors = self.select_phone_async(mgr, fid)
            self.assertFalse(passport.phone_sent.wait(0.02))
            selection.join(1)
            self.assertLess(time.monotonic() - start, 1)
        self.assertFalse(selection.is_alive())
        self.assertFalse(results)
        self.assertEqual(errors[0].code, "LOGIN_FLOW_BUSY")
        self.assertFalse(passport.send_cookies)
        self.assertEqual(mgr.twofa_status(fid)["status"], "waiting")
        self.assertFalse(mgr._flows[fid]["pushCancel"].is_set())
        passport.release_poll.set()
        # Explicit retry can use the response that finishes afterwards.
        retry = mgr.select_2fa_channel(fid, "phone")
        self.assertEqual(retry["channel"], "phone")
        self.assertIn("stage=polled", passport.send_cookies[-1])
        old_worker.join(1)
        self.assertFalse(old_worker.is_alive())
        self.assertEqual(mgr._flows[fid]["ac"]["stage"], "phone")
        self.assertEqual(passport.confirm_posts, 0)

    def test_switch_does_not_send_when_current_poll_fails_without_response(self):
        passport = PushPassport()
        passport.hold_first_poll = True
        passport.poll_reply = http.client.BadStatusLine("fixture")
        mgr, fid = self.open_push(passport)
        self.assertTrue(passport.first_poll.wait(1))
        selection, results, errors = self.select_phone_async(mgr, fid)
        self.assertFalse(passport.phone_sent.wait(0.05))
        passport.release_poll.set()
        selection.join(1)
        self.assertFalse(selection.is_alive())
        self.assertFalse(results)
        self.assertEqual(errors[0].code, "LOGIN_FLOW_BUSY")
        self.assertFalse(passport.send_cookies)
        self.wait_error(mgr, fid)
        self.assertEqual(mgr.select_2fa_channel(fid, "phone")["channel"], "phone")

    def test_cancel_or_close_wakes_selector_before_blocked_poll_returns(self):
        for action in ("cancel", "close"):
            with self.subTest(action=action):
                passport = PushPassport()
                passport.hold_first_poll = True
                mgr, fid = self.open_push(passport)
                self.assertTrue(passport.first_poll.wait(1))
                old_worker = next(t for t in threading.enumerate() if t.name == f"mcb-2fa-{fid[:8]}")
                selection, results, errors = self.select_phone_async(mgr, fid)
                self.assertFalse(passport.phone_sent.wait(0.05))
                if action == "cancel":
                    mgr.cancel(fid)
                else:
                    mgr.close()
                # The old network request has not returned. Cancelling its
                # flow should immediately wake the waiting selection anyway.
                selection.join(1)
                self.assertFalse(selection.is_alive())
                self.assertTrue(old_worker.is_alive())
                self.assertFalse(results)
                self.assertEqual(errors[0].code, "LOGIN_FLOW_NOT_FOUND")
                self.assertFalse(passport.send_cookies)
                passport.release_poll.set()
                old_worker.join(1)
                self.assertFalse(old_worker.is_alive())
                self.assertNotIn(fid, mgr._flows)

    def test_cancelled_or_expired_flow_during_poll_cannot_affect_new_login(self):
        for cancel_selection in (True, False):
            with self.subTest(cancel_selection=cancel_selection):
                passport = PushPassport()
                passport.hold_first_poll = True
                mgr, fid = self.open_push(passport)
                self.assertTrue(passport.first_poll.wait(1))
                old_worker = next(t for t in threading.enumerate() if t.name == f"mcb-2fa-{fid[:8]}")
                if cancel_selection:
                    selection, results, errors = self.select_phone_async(mgr, fid)
                    self.assertFalse(passport.phone_sent.wait(0.05))
                    mgr.cancel(fid)
                else:
                    with mgr._lock:
                        mgr._flows[fid]["updatedAt"] = time.monotonic() - auth.PASSWORD_FLOW_TTL_SEC - 1
                    with self.assertRaises(auth.MiCloudError):
                        mgr.twofa_status(fid)
                new = mgr.start("another-fixture@example.invalid", "fixture")["flowId"]
                self.assertNotEqual(new, fid)
                passport.release_poll.set()
                old_worker.join(1)
                self.assertFalse(old_worker.is_alive())
                if cancel_selection:
                    selection.join(1)
                    self.assertFalse(selection.is_alive())
                    self.assertFalse(results)
                    self.assertEqual(errors[0].code, "LOGIN_FLOW_NOT_FOUND")
                self.assertFalse(passport.send_cookies)
                self.assertEqual(mgr._flows[new]["ac"]["stage"], "identity")
                self.assertNotIn(fid, mgr._flows)

    def test_failed_confirmation_retains_latest_cookie_for_other_channel(self):
        for reply in ((200, _json({"code": 70014})), (503, b""),
                      (200, b"<malformed>")):
            with self.subTest(reply=reply):
                passport = PushPassport()
                passport.poll_reply = (200, _json({"code": 0, "confirmResult": "fixture"}))
                passport.verify_reply = reply
                mgr, fid = self.open_push(passport)
                self.wait_error(mgr, fid)
                mgr.select_2fa_channel(fid, "phone")
                self.assertIn("stage=confirmed", passport.send_cookies[-1])

    def test_protocol_errors_report_push_error_instead_of_hanging(self):
        for stage in ("poll", "verify"):
            with self.subTest(stage=stage):
                passport = PushPassport()
                if stage == "poll":
                    passport.poll_reply = http.client.BadStatusLine("fixture")
                else:
                    passport.poll_reply = (200, _json({"code": 0, "confirmResult": "fixture"}))
                    passport.verify_reply = http.client.ResponseNotReady()
                mgr, fid = self.open_push(passport)
                self.wait_error(mgr, fid)

    def test_push_send_accepts_empty_or_explicit_success_only(self):
        for body, accepted in (
            (b"", True), (b" \r\n ", True), (_json({"code": 0}), True),
            (b'miAccFactorPushHandler({"code":0})', True),
            (b"<html>fixture</html>", False), (b'{"code":', False), (b"[]", False),
            (_json({}), False), (_json({"code": "unknown"}), False), (_json({"code": 42}), False),
        ):
            with self.subTest(body=body):
                passport = PushPassport()
                passport.send_reply = 200, body
                mgr = self.manager(passport)
                fid = mgr.start("fixture", "fixture")["flowId"]
                with mock.patch.object(threading.Thread, "start") as start:
                    if accepted:
                        self.assertTrue(mgr.select_2fa_channel(fid, "device_push")["challengeSent"])
                        start.assert_called_once()
                    else:
                        with self.assertRaises(auth.MiCloudError) as err:
                            mgr.select_2fa_channel(fid, "device_push")
                        self.assertEqual(err.exception.code, "LOGIN_2FA_SEND_FAILED")
                        start.assert_not_called()
                        self.assertNotEqual(mgr.twofa_status(fid)["status"], "waiting")

    def test_identity_endpoints_use_account_hosts_and_path_only_rewrite(self):
        for field in ("notification", "push_url", "lp"):
            with self.subTest(field=field):
                passport = PushPassport()
                passport.flags = [33554432]
                setattr(passport, field, "https://other.mi.com/fixture")
                mgr = self.manager(passport)
                with self.assertRaises(auth.MiCloudError) as err:
                    mgr.start("fixture", "fixture")
                self.assertEqual(err.exception.code, "UNTRUSTED_ENDPOINT")
                self.assertFalse(any(urlsplit(url).hostname == "other.mi.com" for url in passport.urls))
        passport = PushPassport()
        passport.notification += "?context=/fe/service/identity/authStart"
        mgr = self.manager(passport)
        mgr.start("fixture", "fixture")
        list_url = next(urlsplit(url) for url in passport.urls if urlsplit(url).path == "/identity/list")
        self.assertEqual(list_url.query, "context=/fe/service/identity/authStart")

    def test_qr_poll_accepts_relative_url_and_rejects_controls(self):
        for lp, accepted in (("/poll", True), ("\n/poll", False), ("/po\tll", False)):
            with self.subTest(lp=lp):
                observed = []
                polled = threading.Event()

                def http(url, **_kw):
                    observed.append(url)
                    path = urlsplit(url).path
                    if path == "/pass/serviceLogin":
                        return 200, _headers(), _json({"qs": "fixture", "callback": "fixture", "_sign": "fixture"})
                    if path == "/longPolling/loginUrl":
                        return 200, _headers(), _json({"code": 0, "qr": "https://account.xiaomi.com/qr", "lp": lp})
                    if path == "/qr":
                        return 200, _headers(), b"\x89PNG\r\n\x1a\nfixture"
                    if path == "/poll":
                        polled.set()
                        return 200, _headers(), _json({"code": 70008})
                    self.fail("unexpected fixture route")

                mgr = auth.QrLoginManager(http_fn=http, on_completed=lambda *_: self.fail("unexpected completion"))
                if accepted:
                    fid = mgr.start()["flowId"]
                    self.addCleanup(mgr.cancel, fid)
                    self.assertTrue(polled.wait(1))
                    self.assertIn("https://account.xiaomi.com/poll", observed)
                else:
                    with self.assertRaises(auth.MiCloudError) as err:
                        mgr.start()
                    self.assertEqual(err.exception.code, "UNTRUSTED_ENDPOINT")
                    self.assertFalse(polled.is_set())


if __name__ == "__main__":
    unittest.main()
