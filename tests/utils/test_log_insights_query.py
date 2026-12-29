"""
Tests for utils/log_insights_query.py - the security boundary for the
Gemini-generated CloudWatch Logs Insights filter condition used by the
optional Log Investigation feature. Gemini only ever proposes the text
inside one `filter` stage; everything here exists to make sure a
proposal that doesn't match the documented grammar exactly is rejected,
never "repaired" or partially accepted.
"""
import unittest

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

from config.settings import LOG_INSIGHTS_QUERY_LIMIT, LOG_QUERY_FILTER_MAX_LENGTH
from utils.log_insights_query import (
    FilterValidationError,
    build_fallback_filter,
    build_query,
    validate_filter_expression,
)


class TestValidateFilterExpressionAccepts(unittest.TestCase):

    def test_simple_like(self):
        result = validate_filter_expression('@message like "OutOfMemoryError"')
        self.assertEqual(result, '@message like "OutOfMemoryError"')

    def test_not_like(self):
        validate_filter_expression('@message not like "healthcheck"')

    def test_equality_operators(self):
        validate_filter_expression('@message = "exact text"')
        validate_filter_expression('@message != "exact text"')

    def test_and_or_combination(self):
        validate_filter_expression(
            '@message like "OutOfMemoryError" or @message like "exit code 137"'
        )

    def test_not_and_parentheses(self):
        validate_filter_expression(
            'not (@message like "healthcheck") and @message like "timeout"'
        )

    def test_single_quoted_string(self):
        validate_filter_expression("@message like 'connection refused'")

    def test_strips_surrounding_whitespace(self):
        result = validate_filter_expression('  @message like "error"  ')
        self.assertEqual(result, '@message like "error"')


class TestValidateFilterExpressionRejects(unittest.TestCase):

    def test_empty_string(self):
        with self.assertRaises(FilterValidationError):
            validate_filter_expression("")

    def test_none(self):
        with self.assertRaises(FilterValidationError):
            validate_filter_expression(None)

    def test_whitespace_only(self):
        with self.assertRaises(FilterValidationError):
            validate_filter_expression("   ")

    def test_pipe_chaining_rejected(self):
        with self.assertRaises(FilterValidationError):
            validate_filter_expression('@message like "error" | limit 999999')

    def test_disallowed_field(self):
        with self.assertRaises(FilterValidationError):
            validate_filter_expression('@logStream like "error"')

    def test_regex_literal_rejected(self):
        with self.assertRaises(FilterValidationError):
            validate_filter_expression("@message like /error.*/")

    def test_unrecognized_keyword_rejected(self):
        with self.assertRaises(FilterValidationError):
            validate_filter_expression('@message like "error" xor @message like "fail"')

    def test_unbalanced_parentheses_rejected(self):
        with self.assertRaises(FilterValidationError):
            validate_filter_expression('(@message like "error"')

    def test_trailing_garbage_rejected(self):
        with self.assertRaises(FilterValidationError):
            validate_filter_expression('@message like "error") ; stats count()')

    def test_missing_operator_rejected(self):
        with self.assertRaises(FilterValidationError):
            validate_filter_expression('@message "error"')

    def test_too_long_rejected(self):
        huge = '@message like "' + ("a" * LOG_QUERY_FILTER_MAX_LENGTH) + '"'
        with self.assertRaises(FilterValidationError):
            validate_filter_expression(huge)

    def test_dollar_and_backtick_rejected(self):
        with self.assertRaises(FilterValidationError):
            validate_filter_expression('@message like "$(whoami)"`')


class TestBuildQuery(unittest.TestCase):

    def test_skeleton_contains_validated_expression_unchanged(self):
        query = build_query('@message like "OutOfMemoryError"')
        self.assertIn('@message like "OutOfMemoryError"', query)

    def test_skeleton_fields_and_sort_are_fixed(self):
        query = build_query('@message like "x"')
        self.assertIn("fields @timestamp, @message", query)
        self.assertIn("sort @timestamp asc", query)

    def test_skeleton_limit_comes_from_config_not_caller(self):
        query = build_query('@message like "x"')
        self.assertIn(f"limit {LOG_INSIGHTS_QUERY_LIMIT}", query)

    def test_log_stream_scoping_adds_a_code_controlled_filter_stage(self):
        query = build_query('@message like "x"', log_stream="i-0abc123")
        self.assertIn('@logStream = "i-0abc123"', query)

    def test_log_stream_value_is_escaped(self):
        query = build_query('@message like "x"', log_stream='weird"stream')
        self.assertIn('@logStream = "weird\\"stream"', query)

    def test_no_log_stream_omits_that_stage(self):
        query = build_query('@message like "x"')
        self.assertNotIn("@logStream", query)

    def test_skeleton_has_no_second_filter_or_limit_stage_from_caller(self):
        # Even if a validated expression could never contain "|" (the
        # validator already rejects it), confirm the skeleton itself
        # only ever has exactly one filter/limit stage.
        query = build_query('@message like "x"')
        self.assertEqual(query.count("| filter"), 1)
        self.assertEqual(query.count("| limit"), 1)


class TestBuildFallbackFilter(unittest.TestCase):

    def test_empty_tokens_returns_none(self):
        self.assertIsNone(build_fallback_filter([]))

    def test_builds_or_chain_of_like_clauses(self):
        result = build_fallback_filter(["error", "timeout"])
        self.assertEqual(result, '@message like "error" or @message like "timeout"')

    def test_fallback_output_itself_passes_validation(self):
        # The fallback must never produce something the validator would
        # reject - it's meant to be a guaranteed-safe escape hatch.
        result = build_fallback_filter(["error", "timeout"])
        validate_filter_expression(result)

    def test_escapes_embedded_quotes(self):
        result = build_fallback_filter(['say "hi"'])
        self.assertEqual(result, '@message like "say \\"hi\\""')
        validate_filter_expression(result)

    def test_caps_at_twenty_tokens(self):
        tokens = [f"token{i}" for i in range(30)]
        result = build_fallback_filter(tokens)
        self.assertEqual(result.count(" or "), 19)


if __name__ == "__main__":
    unittest.main()
