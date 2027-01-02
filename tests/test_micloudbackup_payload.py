"""Table-driven edge-case tests for shared MiCloud API payload unwrapping."""
from __future__ import annotations

import unittest

if __package__:
    from . import test_micloudbackup_backend as fixture
else:  # unittest discover -s tests
    import test_micloudbackup_backend as fixture

auth = fixture.auth


class UnwrapApiPayloadTest(unittest.TestCase):
    def test_unwrap_api_payload_edge_cases(self) -> None:
        raw_no_code = {"entries": [1, 2]}
        raw_no_code_list_data = {"data": [1, 2]}
        cases = (
            ("int_zero", {"code": 0, "data": {"ok": True}}, (0, {"ok": True})),
            ("int_positive", {"code": 50202, "data": {"x": 1}}, (50202, {"x": 1})),
            ("int_negative", {"code": -1, "data": {"err": True}}, (-1, {"err": True})),
            ("str_zero", {"code": "0", "data": {"a": 1}}, (0, {"a": 1})),
            ("str_negative", {"code": "-100", "data": {"a": 2}}, (-100, {"a": 2})),
            ("bool_true_rejected", {"code": True, "data": {"a": 1}}, (None, {"a": 1})),
            ("bool_false_rejected", {"code": False, "data": {"a": 1}}, (None, {"a": 1})),
            ("str_non_numeric", {"code": "abc", "data": {"a": 1}}, (None, {"a": 1})),
            ("str_dash_only", {"code": "-", "data": {"a": 1}}, (None, {"a": 1})),
            ("code_with_list_data", {"code": 0, "data": ["not", "dict"]}, (0, {})),
            ("code_with_none_data", {"code": 0, "data": None}, (0, {})),
            ("no_code_no_data", raw_no_code, (None, raw_no_code)),
            ("no_code_list_data", raw_no_code_list_data, (None, raw_no_code_list_data)),
            ("no_code_dict_data", {"data": {"inner": 1}}, (None, {"inner": 1})),
        )
        for name, payload, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(auth.unwrap_api_payload(payload), expected)


if __name__ == "__main__":
    unittest.main()
