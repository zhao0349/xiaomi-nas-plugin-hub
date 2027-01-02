"""Synthetic resend regressions: a refused resend must not invent or destroy a ticket."""

from __future__ import annotations

import threading
import unittest
import urllib.parse
from typing import Any

from tests.test_micloudbackup_backend import auth
from tests.test_micloudbackup_captcha_refresh import _headers, _json


class _TicketPassport:
    def __init__(self, *, options=(4, 8), trust=None):
        self.options = list(options)
        self.trust = trust
        self.responses: dict[str, list[Any]] = {"phone": [], "email": []}
        self.verify_responses: list[dict[str, Any]] = [{"code": 0}]
        self.sends: list[tuple[str, str]] = []
        self.verifies: list[tuple[str, dict[str, list[str]], str]] = []
        self.push_count = 0
        self.poll_started = threading.Event()
        self.poll_release = threading.Event()

    def http(self, url, *, method="GET", data=None, headers=None, **_kwargs):
        path = urllib.parse.urlsplit(url).path
        form = urllib.parse.parse_qs((data or b"").decode("utf-8"))
        cookie = (headers or {}).get("Cookie", "")
        if path == "/pass/serviceLogin":
            return 200, _headers(), _json({"_sign": "fixture", "qs": "fixture", "callback": "https://i.mi.com/sts"})
        if path == "/pass/serviceLoginAuth2":
            return 200, _headers(), _json({"notificationUrl": "/fe/service/identity/authStart"})
        if path == "/identity/list":
            result = {"code": 2, "options": self.options}
            if self.trust is not None:
                result["trustCheckBoxSelected"] = self.trust
            return 200, _headers(), _json(result)
        if path == "/identity/auth/deviceAuth" and method == "GET":
            return 200, _headers(), _json({"code": 0, "type": "push",
                "pushUrl": "https://account.xiaomi.com/identity/auth/pushStart",
                "lp": "https://lp.account.xiaomi.com/identity/lp"})
        if path == "/identity/auth/pushStart":
            self.push_count += 1
            return 200, _headers(), _json({"code": 0 if self.push_count == 1 else 20024})
        if path == "/identity/lp":
            self.poll_started.set()
            self.poll_release.wait(2)
            return 200, _headers(), _json({"code": 70016})
        for channel, suffix in (("phone", "Phone"), ("email", "Email")):
            if path == f"/identity/auth/send{suffix}Ticket":
                self.sends.append((channel, form["retry"][0]))
                result = self.responses[channel].pop(0)
                if isinstance(result, Exception):
                    raise result
                status, body = result if isinstance(result, tuple) else (200, result)
                return status, _headers(f"session=send{len(self.sends)}"), _json(body)
            if path == f"/identity/auth/verify{suffix}":
                if method == "GET":
                    return 200, _headers(), _json({"code": 0})
                self.verifies.append((channel, form, cookie))
                result = self.verify_responses.pop(0)
                headers = _headers("userId=100", "passToken=fixture") if result["code"] == 0 else _headers()
                return 200, headers, _json(result)
        raise AssertionError(f"unexpected fixture path: {path}")


class ResendRetentionTest(unittest.TestCase):
    def make_manager(self, passport):
        mgr = auth.PasswordLoginManager(http_fn=passport.http,
                                        on_completed=lambda *_: {"accountId": "fixture"})
        self.addCleanup(mgr.close)
        self.addCleanup(passport.poll_release.set)
        return mgr

    def test_limited_resend_keeps_only_the_previous_current_ticket(self):
        for channel in ("phone", "email"):
            for code in (20024, 1006):
                with self.subTest(channel=channel, code=code):
                    passport = _TicketPassport()
                    passport.responses[channel] = [{"code": 0}, {"code": code, "values": {"wt": 60}}]
                    mgr = self.make_manager(passport)
                    fid = mgr.start("fixture", "fixture")["flowId"]
                    self.assertTrue(mgr.select_2fa_channel(fid, channel)["challengeSent"])
                    limited = mgr.select_2fa_channel(fid, channel)
                    self.assertTrue(limited["challengeSent"])
                    self.assertIn("sendError", limited)
                    self.assertGreater(limited["resendCooldownSec"], 0)
                    local = mgr.select_2fa_channel(fid, channel)
                    self.assertTrue(local["challengeSent"])
                    self.assertIn("sendError", local)
                    self.assertGreater(local["resendCooldownSec"], 0)
                    self.assertEqual(passport.sends, [(channel, "0"), (channel, "1")])
                    self.assertEqual(mgr.verify_2fa(fid, "123456")["status"], "completed")
                    self.assertEqual(len(passport.verifies), 1)
                    self.assertIn("session=send2", passport.verifies[0][2])

    def test_failed_switch_restores_only_the_previous_confirmed_ticket(self):
        for code in (20024, 1006, 70022):
            with self.subTest(code=code):
                passport = _TicketPassport()
                passport.responses["phone"] = [{"code": 0, "values": {"wt": 60}}]
                passport.responses["email"] = [{"code": code, "values": {"wt": 60}}]
                mgr = self.make_manager(passport)
                fid = mgr.start("fixture", "fixture")["flowId"]
                phone = mgr.select_2fa_channel(fid, "phone")
                self.assertGreater(phone["resendCooldownSec"], 0)
                restored = mgr.select_2fa_channel(fid, "email")
                self.assertEqual(restored["channel"], "phone")
                self.assertTrue(restored["challengeSent"])
                self.assertIn("sendError", restored)
                self.assertGreater(restored["resendCooldownSec"], 0)
                if code in (20024, 1006):
                    # Local rate limit won't send another message or abandon the confirmed original channel.
                    self.assertEqual(mgr.select_2fa_channel(fid, "email")["channel"], "phone")
                self.assertEqual(mgr.select_2fa_channel(fid, "phone")["channel"], "phone")
                self.assertEqual(passport.sends, [("phone", "0"), ("email", "0")])
                self.assertEqual(mgr.verify_2fa(fid, "123456")["status"], "completed")
                self.assertEqual(passport.verifies[0][0], "phone")
                self.assertIn("session=send2", passport.verifies[0][2])

    def test_first_failure_and_successful_switch_do_not_invent_a_ticket(self):
        passport = _TicketPassport()
        passport.responses["phone"] = [{"code": 20024, "values": {"wt": 60}}]
        mgr = self.make_manager(passport)
        fid = mgr.start("fixture", "fixture")["flowId"]
        with self.assertRaises(auth.MiCloudError):
            mgr.select_2fa_channel(fid, "phone")
        with self.assertRaises(auth.MiCloudError) as err:
            mgr.verify_2fa(fid, "123456")
        self.assertEqual(err.exception.code, "LOGIN_INVALID_INPUT")
        self.assertFalse(passport.verifies)

        passport = _TicketPassport()
        passport.responses["phone"] = [{"code": 0, "data": {"wt": 60}}]
        passport.responses["email"] = [{"code": 0}]
        mgr = self.make_manager(passport)
        fid = mgr.start("fixture", "fixture")["flowId"]
        mgr.select_2fa_channel(fid, "phone")
        self.assertEqual(mgr.select_2fa_channel(fid, "email")["channel"], "email")
        retained = mgr.select_2fa_channel(fid, "phone")
        # The previous SMS is no longer the current ticket after a *successful*
        # switch. A cooldown rejection must preserve email, not revive SMS.
        self.assertEqual(retained["channel"], "email")
        self.assertTrue(retained["challengeSent"])
        self.assertIn("sendError", retained)
        self.assertEqual(passport.sends, [("phone", "0"), ("email", "0")])
        self.assertEqual(mgr.verify_2fa(fid, "123456")["status"], "completed")
        self.assertEqual(passport.verifies[0][0], "email")

    def test_send_quota_is_distinct_from_account_lock_or_expired_session(self):
        for response in ({"code": 70022}, {"code": 10023}, {"code": 21307},
                         (401, {"code": 20024}), (403, {"code": 70022}), {}):
            with self.subTest(response=response):
                passport = _TicketPassport(options=(4,))
                passport.responses["phone"] = [{"code": 0}, response]
                mgr = self.make_manager(passport)
                fid = mgr.start("fixture", "fixture")["flowId"]
                if response == {"code": 70022}:
                    retained = mgr.select_2fa_channel(fid, "phone")
                    self.assertTrue(retained["challengeSent"])
                    self.assertIn("sendError", retained)
                    self.assertEqual(mgr.verify_2fa(fid, "123456")["status"], "completed")
                else:
                    with self.assertRaises(auth.MiCloudError):
                        mgr.select_2fa_channel(fid, "phone")
                    with self.assertRaises(auth.MiCloudError):
                        mgr.verify_2fa(fid, "123456")
                    self.assertFalse(passport.verifies)

    def test_unknown_network_result_keeps_only_previously_confirmed_ticket(self):
        for confirmed in (False, True):
            passport = _TicketPassport()
            passport.responses["phone"] = [{"code": 0}]
            passport.responses["email"] = [TimeoutError("fixture")]
            mgr = self.make_manager(passport)
            fid = mgr.start("fixture", "fixture")["flowId"]
            if confirmed:
                mgr.select_2fa_channel(fid, "phone")
                restored = mgr.select_2fa_channel(fid, "email")
                self.assertEqual(restored["channel"], "phone")
                self.assertTrue(restored["challengeSent"])
                self.assertIn("结果未知", restored["sendError"])
                self.assertEqual(mgr.verify_2fa(fid, "123456")["status"], "completed")
                self.assertEqual(passport.verifies[0][0], "phone")
                self.assertEqual(passport.sends, [("phone", "0"), ("email", "0")])
            else:
                with self.assertRaises(auth.MiCloudError):
                    mgr.select_2fa_channel(fid, "email")
                with self.assertRaises(auth.MiCloudError):
                    mgr.verify_2fa(fid, "123456")
                self.assertFalse(passport.verifies)
                self.assertEqual(passport.sends, [("email", "0")])

    def test_chained_same_channel_cannot_reuse_a_consumed_ticket_or_rate_limit(self):
        passport = _TicketPassport(options=(4,))
        passport.responses["phone"] = [{"code": 0}, {"code": 20024, "values": {"wt": 60}}, {"code": 0}]
        passport.verify_responses = [{"code": 2, "options": [4]}, {"code": 0}]
        mgr = self.make_manager(passport)
        fid = mgr.start("fixture", "fixture")["flowId"]
        self.assertTrue(mgr.select_2fa_channel(fid, "phone")["challengeSent"])
        followup = mgr.verify_2fa(fid, "123456")
        self.assertFalse(followup["challengeSent"])
        with self.assertRaises(auth.MiCloudError):
            mgr.verify_2fa(fid, "123456")
        self.assertTrue(mgr.select_2fa_channel(fid, "phone")["challengeSent"])
        self.assertEqual(passport.sends, [("phone", "0"), ("phone", "1"), ("phone", "0")])
        self.assertEqual(mgr.verify_2fa(fid, "234567")["status"], "completed")

    def test_failed_push_restart_stops_reporting_the_old_worker(self):
        passport = _TicketPassport(options=(33554432,))
        mgr = self.make_manager(passport)
        fid = mgr.start("fixture", "fixture")["flowId"]
        self.assertTrue(passport.poll_started.wait(2))
        self.assertEqual(mgr.twofa_status(fid)["status"], "waiting")
        try:
            with self.assertRaises(auth.MiCloudError):
                mgr.select_2fa_channel(fid, "device_push")
            self.assertEqual(mgr.twofa_status(fid)["status"], "idle")
            self.assertIsNone(mgr._flows[fid].get("pushCancel"))
        finally:
            passport.poll_release.set()
        self.assertEqual(passport.push_count, 2)

    def test_trust_string_forms_are_boolean_not_truthy(self):
        for raw, expected in (("true", "true"), ("false", "false"), ("other", "false"),
                              (True, "true"), (False, "false"), (None, "true")):
            with self.subTest(trust=raw):
                passport = _TicketPassport(options=(4,), trust=raw)
                passport.responses["phone"] = [{"code": 0}]
                mgr = self.make_manager(passport)
                fid = mgr.start("fixture", "fixture")["flowId"]
                self.assertEqual(mgr.verify_2fa(fid, "123456")["status"], "completed")
                self.assertEqual(passport.verifies[0][1]["trust"], [expected])
