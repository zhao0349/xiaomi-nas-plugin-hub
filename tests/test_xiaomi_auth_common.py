"""Offline contracts of the shared Xiaomi account diagnostic primitives."""

from __future__ import annotations

import unittest

from hub.services.xiaomi_auth import login_stage_fields


class XiaomiAuthDiagnosticsTests(unittest.TestCase):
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
