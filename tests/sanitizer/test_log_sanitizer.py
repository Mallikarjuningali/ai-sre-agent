"""
Tests for llm/log_sanitizer.py (issue #12 - this module had zero test
coverage despite being the one place that redacts secrets/PII out of
raw log text before it reaches Gemini). Purely in-memory, no AWS/Gemini
calls.
"""
import unittest

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

from llm.log_sanitizer import LogSanitizer, _sanitize_text


class TestSanitizeTextRedactionRules(unittest.TestCase):

    def test_redacts_db_connection_string(self):
        text = "connecting to postgres://user:pass@db.internal:5432/prod"
        self.assertIn("<REDACTED_CONNECTION_STRING>", _sanitize_text(text))
        self.assertNotIn("user:pass", _sanitize_text(text))

    def test_redacts_private_url_as_private(self):
        result = _sanitize_text("GET https://payments.internal.corp/v1/charge failed")
        self.assertIn("<PRIVATE_URL>/v1/charge", result)

    def test_redacts_public_url_as_public(self):
        result = _sanitize_text("calling https://api.stripe.com/v1/charges")
        self.assertIn("<PUBLIC_URL>/v1/charges", result)

    def test_redacts_authorization_header(self):
        result = _sanitize_text("Authorization: Bearer abc123.def456")
        self.assertIn("Authorization: <REDACTED>", result)
        self.assertNotIn("abc123", result)

    def test_redacts_bearer_token_standalone(self):
        result = _sanitize_text("sent with bearer eyJhbGciOiJIUzI1NiJ9.payload.sig")
        self.assertIn("Bearer <REDACTED>", result)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", result)

    def test_redacts_aws_access_key(self):
        result = _sanitize_text("using AKIAIOSFODNN7EXAMPLE for auth")
        self.assertIn("<REDACTED_TOKEN>", result)
        self.assertNotIn("AKIAIOSFODNN7EXAMPLE", result)

    def test_redacts_generic_api_key_token(self):
        result = _sanitize_text("key sk-abcdefghijklmnopqrstuvwxyz12345 rejected")
        self.assertIn("<REDACTED_TOKEN>", result)
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz12345", result)

    def test_redacts_labeled_secret_keeping_label(self):
        result = _sanitize_text("password=hunter2reallysecret")
        self.assertEqual(result, "password=<REDACTED>")

    def test_redacts_private_ipv4(self):
        result = _sanitize_text("connection from 10.0.1.5:443 refused")
        self.assertIn("<PRIVATE_IP>:443", result)
        self.assertNotIn("10.0.1.5", result)

    def test_redacts_public_ipv4(self):
        result = _sanitize_text("connection from 8.8.8.8 refused")
        self.assertIn("<PUBLIC_IP>", result)
        self.assertNotIn("8.8.8.8", result)

    def test_redacts_bare_hostname_outside_url(self):
        result = _sanitize_text("could not resolve db-primary.internal.corp")
        self.assertIn("<HOSTNAME>", result)
        self.assertNotIn("db-primary.internal.corp", result)

    def test_preserves_timestamps_status_codes_and_counts(self):
        text = "2026-01-15T10:00:00Z 500 Internal Server Error occurred 3 times"
        self.assertEqual(_sanitize_text(text), text)

    def test_empty_string_passthrough(self):
        self.assertEqual(_sanitize_text(""), "")

    def test_none_passthrough(self):
        self.assertIsNone(_sanitize_text(None))


class TestLogSanitizerSanitize(unittest.TestCase):

    def setUp(self):
        self.sanitizer = LogSanitizer()

    def test_sanitizes_pattern_text_and_examples(self):
        package = {
            "patterns": [
                {
                    "pattern": "connection refused from 10.0.1.5",
                    "examples": ["failed: 10.0.1.5:443 refused", "ok"],
                    "count": 12,
                }
            ],
            "representative_events": [],
            "timeline": [],
        }

        result = self.sanitizer.sanitize(package)

        self.assertNotIn("10.0.1.5", result["patterns"][0]["pattern"])
        self.assertNotIn("10.0.1.5", result["patterns"][0]["examples"][0])
        self.assertEqual(result["patterns"][0]["count"], 12)

    def test_sanitizes_representative_event_messages_only(self):
        package = {
            "patterns": [],
            "representative_events": [
                {"message": "auth failed for token sk-abcdefghijklmnopqrstuvwxyz12345", "timestamp": "2026-01-15T10:00:00Z", "level": "ERROR"},
            ],
            "timeline": [],
        }

        result = self.sanitizer.sanitize(package)

        self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz12345", result["representative_events"][0]["message"])
        self.assertEqual(result["representative_events"][0]["timestamp"], "2026-01-15T10:00:00Z")
        self.assertEqual(result["representative_events"][0]["level"], "ERROR")

    def test_sanitizes_timeline_description_only(self):
        package = {
            "patterns": [],
            "representative_events": [],
            "timeline": [
                {"description": "spike from 10.0.1.5", "window": {"from": "10:00", "to": "10:05"}, "count": 5},
            ],
        }

        result = self.sanitizer.sanitize(package)

        self.assertNotIn("10.0.1.5", result["timeline"][0]["description"])
        self.assertEqual(result["timeline"][0]["window"], {"from": "10:00", "to": "10:05"})
        self.assertEqual(result["timeline"][0]["count"], 5)

    def test_structured_fields_pass_through_untouched(self):
        package = {
            "resource_id": "i-0123456789abcdef0",
            "resource_type": "EC2 Instance",
            "log_source": "/var/log/app.log",
            "limitations": ["truncated to 500 lines"],
            "patterns": [],
            "representative_events": [],
            "timeline": [],
        }

        result = self.sanitizer.sanitize(package)

        self.assertEqual(result["resource_id"], "i-0123456789abcdef0")
        self.assertEqual(result["resource_type"], "EC2 Instance")
        self.assertEqual(result["log_source"], "/var/log/app.log")
        self.assertEqual(result["limitations"], ["truncated to 500 lines"])

    def test_missing_optional_lists_default_to_empty(self):
        result = self.sanitizer.sanitize({})

        self.assertEqual(result["patterns"], [])
        self.assertEqual(result["representative_events"], [])
        self.assertEqual(result["timeline"], [])

    def test_does_not_mutate_input(self):
        package = {
            "patterns": [{"pattern": "10.0.1.5 failed", "examples": []}],
            "representative_events": [],
            "timeline": [],
        }

        self.sanitizer.sanitize(package)

        self.assertEqual(package["patterns"][0]["pattern"], "10.0.1.5 failed")


if __name__ == "__main__":
    unittest.main()
