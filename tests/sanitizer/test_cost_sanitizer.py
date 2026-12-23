"""
Tests for llm/cost_sanitizer.py (issue #12 - zero prior coverage).
Purely in-memory, no AWS/Gemini calls.
"""
import unittest

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

from llm.cost_sanitizer import CostSanitizer


class TestCostSanitizer(unittest.TestCase):

    def setUp(self):
        self.sanitizer = CostSanitizer()

    def test_redacts_bare_account_id_value(self):
        context = {"account_info": {"id_value": "111122223333"}}

        result = self.sanitizer.sanitize(context)

        self.assertEqual(result["account_info"]["id_value"], "[redacted]")

    def test_redacts_arn_value(self):
        context = {"resource": "arn:aws:ce::111122223333:anomalymonitor/abc"}

        result = self.sanitizer.sanitize(context)

        self.assertEqual(result["resource"], "[redacted]")

    def test_drops_sensitive_keys_entirely(self):
        context = {
            "account_id": "111122223333",
            "accountid": "111122223333",
            "linked_account": "111122223333",
            "monitor_arn": "arn:aws:ce::111122223333:anomalymonitor/abc",
            "arn": "arn:aws:ce::111122223333:anomalymonitor/abc",
            "service": "Amazon EC2",
        }

        result = self.sanitizer.sanitize(context)

        self.assertEqual(result, {"service": "Amazon EC2"})

    def test_sensitive_key_matching_is_case_and_space_insensitive(self):
        context = {"Account ID": "111122223333", "service": "Amazon EC2"}

        result = self.sanitizer.sanitize(context)

        self.assertEqual(result, {"service": "Amazon EC2"})

    def test_operational_fields_untouched(self):
        context = {
            "date": "2026-01-15",
            "amount": 42.5,
            "service": "Amazon EC2",
            "region": "us-east-1",
            "currency": "USD",
            "status": "available",
        }

        result = self.sanitizer.sanitize(context)

        self.assertEqual(result, context)

    def test_recurses_into_nested_lists_and_dicts(self):
        context = {
            "anomalies": [
                {
                    "monitor_arn": "arn:aws:ce::111122223333:anomalymonitor/abc",
                    "root_causes": [
                        {"linked_account": "111122223333", "service": "Amazon EC2"}
                    ],
                }
            ]
        }

        result = self.sanitizer.sanitize(context)

        self.assertEqual(result["anomalies"][0], {
            "root_causes": [{"service": "Amazon EC2"}],
        })

    def test_number_that_looks_like_account_id_is_not_redacted(self):
        # Only strings are pattern-matched - an int/float account id never
        # reaches this sanitizer as anything but a string in practice, but
        # the _scrub() type check should not mistakenly stringify/redact it.
        context = {"count": 111122223333}

        result = self.sanitizer.sanitize(context)

        self.assertEqual(result["count"], 111122223333)

    def test_twelve_digit_substring_inside_longer_string_not_redacted(self):
        context = {"note": "order 111122223333999 shipped"}

        result = self.sanitizer.sanitize(context)

        self.assertEqual(result["note"], "order 111122223333999 shipped")

    def test_does_not_mutate_input(self):
        context = {"account_id": "111122223333", "service": "Amazon EC2"}

        self.sanitizer.sanitize(context)

        self.assertEqual(context, {"account_id": "111122223333", "service": "Amazon EC2"})


if __name__ == "__main__":
    unittest.main()
