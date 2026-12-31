"""Synthetic resend regressions: a refused resend must not invent or destroy a ticket."""

from __future__ import annotations

import unittest

from tests._micloud_auth_fixtures import FakePassport
from tests.test_micloudbackup_backend import auth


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
                    passport = FakePassport(mode="ticket")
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
                passport = FakePassport(mode="ticket")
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
        passport = FakePassport(mode="ticket")
        passport.responses["phone"] = [{"code": 20024, "values": {"wt": 60}}]
        mgr = self.make_manager(passport)
        fid = mgr.start("fixture", "fixture")["flowId"]
        with self.assertRaises(auth.MiCloudError):
            mgr.select_2fa_channel(fid, "phone")
        with self.assertRaises(auth.MiCloudError) as err:
            mgr.verify_2fa(fid, "123456")
        self.assertEqual(err.exception.code, "LOGIN_INVALID_INPUT")
        self.assertFalse(passport.verifies)

        passport = FakePassport(mode="ticket")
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
                passport = FakePassport(mode="ticket", options=(4,))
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
            passport = FakePassport(mode="ticket")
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
        passport = FakePassport(mode="ticket", options=(4,))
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
        passport = FakePassport(mode="ticket", options=(33554432,))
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
                passport = FakePassport(mode="ticket", options=(4,), trust=raw)
                passport.responses["phone"] = [{"code": 0}]
                mgr = self.make_manager(passport)
                fid = mgr.start("fixture", "fixture")["flowId"]
                self.assertEqual(mgr.verify_2fa(fid, "123456")["status"], "completed")
                self.assertEqual(passport.verifies[0][1]["trust"], [expected])
