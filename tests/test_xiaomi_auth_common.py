"""Offline contracts of the shared Xiaomi account diagnostic primitives."""

from __future__ import annotations

import unittest

from hub.services.xiaomi_auth import is_allowed_xiaomi_https_url, login_stage_fields, log_poll_changes


class XiaomiAuthDiagnosticsTests(unittest.TestCase):
    def test_public_url_policy_keeps_the_user_login_on_official_https_origins(self):
        for url, allowed in (
            ("https://account.xiaomi.com/", True), ("https://i.mi.com:443/", True),
            ("http://account.xiaomi.com/", False), ("https://example.org/", False),
            ("https://account.xiaomi.com:8443/", False),
        ):
            with self.subTest(url=url):
                self.assertEqual(is_allowed_xiaomi_https_url(url), allowed)

    def test_non_identifying_fields_survive_but_arbitrary_facts_do_not(self):
        fields = login_stage_fields(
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

        poll = log_poll_changes(emit)
        poll("waiting", mi_code="70016", identity_present=False)
        poll("waiting", mi_code=70016, headers={"Date": "later"}, identity_present=False)
        poll("waiting", mi_code=70016, identity_present=True)
        poll("ok", mi_code=0, identity_present=True)
        log_poll_changes(emit)("ok", mi_code=0, identity_present=True)
        self.assertEqual(events, [("waiting", False), ("waiting", True), ("ok", True), ("ok", True)])

    def test_unrecognized_categories_do_not_escape_diagnostics(self):
        fields = login_stage_fields(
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
        self.assertIsNone(login_stage_fields(mode="password", stage="fixture-data"))
