"""Offline regressions for consecutive password-login identity challenges."""

from __future__ import annotations

import threading
import time
import unittest
import urllib.parse
from typing import Any

from tests.test_micloudbackup_backend import auth
from tests._micloud_auth_fixtures import FakePassport, IDENTITY_FLAGS as _FLAGS


class ConsecutiveIdentityChallengeTest(unittest.TestCase):
    def make_manager(self, passport: FakePassport):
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
                passport = FakePassport(mode="chain", first=first, continuation=continuation, trust=trust)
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
                passport = FakePassport(mode="chain", first="phone", continuation={"code": 2, "options": options})
                mgr, completed = self.make_manager(passport)
                fid = mgr.start("fixture", "fixture")["flowId"]
                if options == [4, 8, 4194304]:
                    next_step = mgr.verify_2fa(fid, "111111")
                    self.assertEqual(set(c["channel"] for c in next_step["availableChannels"]), {"phone", "email"})
                    self.assertFalse(next_step["challengeSent"])
                    # A newly advertised challenge expires through the original
                    # TTL and cannot be reactivated with old choices.
                    mgr._flows[fid]["updatedAt"] -= auth.PASSWORD_FLOW_TTL_SEC + 1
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
        passport = FakePassport(mode="chain", first="phone", continuation={"code": 2, "options": [8]})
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
                passport = FakePassport(mode="chain", first="device_push", continuation={"code": 2, "options": options}, trust=False)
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
