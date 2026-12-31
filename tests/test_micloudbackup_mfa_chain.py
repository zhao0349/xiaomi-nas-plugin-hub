"""Offline regressions for consecutive password-login identity challenges."""

from __future__ import annotations

import threading
import time
import unittest
import urllib.parse
from typing import Any

from hub.services import xiaomi_auth
from tests.test_micloudbackup_backend import auth
from tests.test_micloudbackup_captcha_refresh import _headers, _json


_FLAGS = {"phone": 4, "email": 8, "device_code": 33554432, "device_push": 33554432}


class _ChainPassport:
    def __init__(self, first: str, continuation: dict[str, Any], *, trust: bool | None = None):
        self.first = first
        self.continuation = continuation
        self.trust = trust
        self.chained = False
        self.sent: list[str] = []
        self.submissions: list[tuple[str, dict[str, list[str]], str]] = []
        self.preflight_started: threading.Event | None = None
        self.preflight_release: threading.Event | None = None

    def http(self, url: str, *, method: str = "GET", headers: dict[str, str] | None = None,
             data: bytes | None = None, timeout: float = 30.0):
        path = urllib.parse.urlsplit(url).path
        form = urllib.parse.parse_qs((data or b"").decode("utf-8"))
        cookie = (headers or {}).get("Cookie", "")
        if path == "/pass/serviceLogin":
            return 200, _headers(), _json({"sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "s", "qs": "q"})
        if path == "/pass/serviceLoginAuth2":
            return 200, _headers(), _json({"notificationUrl": "/fe/service/identity/authStart"})
        if path == "/identity/list":
            challenge = {"code": 2, "options": [_FLAGS[self.first]]}
            if self.trust is not None:
                challenge["trustCheckBoxSelected"] = self.trust
            return 200, _headers("stage=first"), _json(challenge)
        if path == "/identity/auth/pushStart":
            self.sent.append(self.first)
            return 200, _headers(), b""
        if path == "/identity/lp":
            return 200, _headers("stage=poll"), _json({"code": 0, "confirmResult": "fixture-confirm"})
        if path == "/identity/auth/sendPhoneTicket":
            self.sent.append("phone")
            return 200, _headers(), _json({"code": 0})
        if path == "/identity/auth/sendEmailTicket":
            self.sent.append("email")
            return 200, _headers(), _json({"code": 0})

        if path == "/identity/auth/verifyPhone":
            channel = "phone"
        elif path == "/identity/auth/verifyEmail":
            channel = "email"
        elif path == "/identity/auth/deviceAuth":
            channel = self.first if self.first.startswith("device_") else "device_code"
        else:
            raise AssertionError(f"unexpected fixture path: {path}")

        if method == "GET":
            if self.chained and self.preflight_started is not None:
                self.preflight_started.set()
                assert self.preflight_release is not None
                assert self.preflight_release.wait(2)
            if channel.startswith("device_"):
                body = {"code": 0, "type": "push" if channel == "device_push" else "code",
                        "pushUrl": "https://account.xiaomi.com/identity/auth/pushStart"}
                if channel == "device_push":
                    body["lp"] = "https://lp.account.xiaomi.com/identity/lp"
                return 200, _headers(), _json(body)
            return 200, _headers(), _json({"code": 0, "maskedPhone": "***", "maskedEmail": "***"})

        self.submissions.append((channel, form, cookie))
        if form.get("ticket") == ["000000"]:
            return 200, _headers("stage=retry"), _json({"code": 42})
        if not self.chained:
            self.chained = True
            return 200, _headers("stage=second"), _json(self.continuation)
        return 200, _headers("userId=300", "passToken=fixture-pass"), _json({"code": 0})


class ConsecutiveIdentityChallengeTest(unittest.TestCase):
    def make_manager(self, passport: _ChainPassport):
        completed = []
        mgr = auth.PasswordLoginManager(
            http_fn=passport.http,
            on_completed=lambda session, relogin: completed.append((session, relogin)) or {"accountId": "fixture"},
        )
        self.addCleanup(mgr.close)
        return mgr, completed

    def test_ticket_chain_preserves_flow_and_trust_without_automatic_send(self):
        for first, second, trust, next_trust in (
            ("phone", "email", False, None),
            ("email", "phone", None, False),
            ("device_code", "phone", False, True),
        ):
            with self.subTest(first=first, second=second):
                continuation = {"code": 2, "options": [_FLAGS[second], 4194304]}
                if next_trust is not None:
                    continuation["trustCheckBoxSelected"] = next_trust
                passport = _ChainPassport(first, continuation, trust=trust)
                mgr, completed = self.make_manager(passport)
                initial = mgr.start("fixture", "fixture", relogin_account_id="existing")
                fid = initial["flowId"]
                self.assertEqual(passport.sent, [first])
                with self.assertRaises(auth.MiCloudError):
                    mgr.verify_2fa(fid, "000000")
                # An unfamiliar verification error does not replay the same ticket.
                self.assertEqual(len(passport.submissions), 1)
                if first != "device_code":
                    self.assertEqual(passport.submissions[0][1]["trust"], ["false" if trust is False else "true"])

                followup = mgr.verify_2fa(fid, "111111")
                self.assertEqual(len(passport.submissions), 2)
                self.assertEqual(followup["status"], "twofa_required")
                self.assertEqual(followup["flowId"], fid)
                self.assertFalse(followup["challengeSent"])
                self.assertEqual([c["channel"] for c in followup["availableChannels"]], [second])
                self.assertEqual(passport.sent, [first])
                self.assertFalse(completed)
                with self.assertRaises(auth.MiCloudError) as err:
                    mgr.verify_2fa(fid, "111111")
                self.assertEqual(err.exception.code, "LOGIN_INVALID_INPUT")
                self.assertEqual(len(passport.submissions), 2)

                mgr.select_2fa_channel(fid, second)
                self.assertEqual(passport.sent, [first, second])
                self.assertEqual(mgr.verify_2fa(fid, "222222")["status"], "completed")
                self.assertEqual(len(passport.submissions), 3)
                self.assertEqual(passport.submissions[-1][1]["trust"], ["true" if next_trust is True else "false"])
                self.assertIn("stage=second", passport.submissions[-1][2])
                self.assertEqual(len(completed), 1)
                self.assertEqual(completed[0][1], "existing")
                self.assertNotIn(fid, mgr._flows)

    def test_chain_multiple_choices_and_unsupported_factor_never_reuse_old_ticket(self):
        for options in ([4, 8, 4194304], [4194304], [], ["phone"]):
            with self.subTest(options=options):
                passport = _ChainPassport("phone", {"code": 2, "options": options})
                mgr, completed = self.make_manager(passport)
                fid = mgr.start("fixture", "fixture")["flowId"]
                if options == [4, 8, 4194304]:
                    next_step = mgr.verify_2fa(fid, "111111")
                    self.assertEqual(set(c["channel"] for c in next_step["availableChannels"]), {"phone", "email"})
                    self.assertFalse(next_step["challengeSent"])
                    # A newly advertised challenge expires through the original
                    # TTL and cannot be reactivated with old choices.
                    mgr._flows[fid]["updatedAt"] -= xiaomi_auth.PASSWORD_FLOW_TTL_SEC + 1
                else:
                    with self.assertRaises(auth.MiCloudError) as err:
                        mgr.verify_2fa(fid, "111111")
                    self.assertEqual(err.exception.code, "LOGIN_2FA_UNSUPPORTED")
                with self.assertRaises(auth.MiCloudError) as expired:
                    mgr.select_2fa_channel(fid, "phone")
                self.assertEqual(expired.exception.code, "LOGIN_FLOW_NOT_FOUND")
                self.assertEqual(passport.sent, ["phone"])
                self.assertEqual(len(passport.submissions), 1)
                self.assertFalse(completed)

    def test_cancel_during_next_challenge_preflight_never_publishes_it(self):
        passport = _ChainPassport("phone", {"code": 2, "options": [8]})
        passport.preflight_started = threading.Event()
        passport.preflight_release = threading.Event()
        mgr, completed = self.make_manager(passport)
        fid = mgr.start("fixture", "fixture")["flowId"]
        errors = []

        def verify():
            try:
                mgr.verify_2fa(fid, "111111")
            except auth.MiCloudError as exc:
                errors.append(exc.code)

        worker = threading.Thread(target=verify)
        worker.start()
        try:
            self.assertTrue(passport.preflight_started.wait(2))
            mgr.cancel(fid)
        finally:
            passport.preflight_release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, ["LOGIN_FLOW_NOT_FOUND"])
        self.assertNotIn(fid, mgr._flows)
        self.assertEqual(passport.sent, ["phone"])
        self.assertFalse(completed)

    def test_confirmed_push_can_chain_to_ticket_or_terminal_error(self):
        for options in ([8], [4194304]):
            with self.subTest(options=options):
                passport = _ChainPassport("device_push", {"code": 2, "options": options}, trust=False)
                mgr, completed = self.make_manager(passport)
                fid = mgr.start("fixture", "fixture", relogin_account_id="existing")["flowId"]
                deadline = time.monotonic() + 2
                status = mgr.twofa_status(fid)
                while status["status"] == "waiting" and time.monotonic() < deadline:
                    threading.Event().wait(0.01)
                    status = mgr.twofa_status(fid)
                self.assertEqual(passport.sent, ["device_push"])
                self.assertFalse(completed)
                self.assertEqual(len(passport.submissions), 1)
                self.assertIn("stage=poll", passport.submissions[0][2])
                if options == [8]:
                    self.assertEqual(status["status"], "twofa_required")
                    self.assertEqual(status["challenge"]["flowId"], fid)
                    self.assertFalse(status["challenge"]["challengeSent"])
                    self.assertEqual(status["challenge"]["channel"], "email")
                    mgr.select_2fa_channel(fid, "email")
                    self.assertEqual(mgr.verify_2fa(fid, "222222")["status"], "completed")
                    self.assertEqual(passport.submissions[-1][1]["trust"], ["false"])
                    self.assertIn("stage=second", passport.submissions[-1][2])
                    self.assertEqual(len(completed), 1)
                else:
                    self.assertEqual(status["status"], "error")
                    self.assertTrue(status["terminal"])
                    with self.assertRaises(auth.MiCloudError):
                        mgr.select_2fa_channel(fid, "device_push")
                    self.assertEqual(passport.sent, ["device_push"])
                    self.assertEqual(len(passport.submissions), 1)
                    self.assertFalse(completed)
