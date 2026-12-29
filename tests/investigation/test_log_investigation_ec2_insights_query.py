"""
Tests for the Gemini-targeted CloudWatch Logs Insights path wired into
api/log_investigation_manager.py::_fetch_ec2_events() /
_resolve_ec2_filter_expression(). No real AWS/Gemini calls - boto3's
logs_client (via collector/logs.py) and LLMEngine are both mocked.
"""
import json
import unittest
from unittest.mock import MagicMock

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

import api.log_investigation_manager as lim
from llm.llm_engine import LLMEngine


def _report():
    return {
        "severity": "HIGH", "summary": "CPU spiked",
        "root_cause": "a runaway process consuming memory", "evidence": [],
    }


def _window():
    from datetime import datetime, UTC
    return {"start": datetime(2026, 12, 23, 14, 0, tzinfo=UTC), "end": datetime(2026, 12, 23, 15, 0, tzinfo=UTC)}


class _Patcher:
    def __init__(self):
        self._originals = []

    def set(self, obj, name, value):
        self._originals.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def restore(self):
        for obj, name, original in reversed(self._originals):
            setattr(obj, name, original)


class TestFetchEc2EventsUsesLogsInsights(unittest.TestCase):

    def setUp(self):
        self.patcher = _Patcher()
        self.patcher.set(
            lim.log_collector, "discover_ec2_log_sources",
            lambda resource_id, source_hints=None: [{"log_group": "/var/log/app", "log_stream": "i-0abc"}],
        )
        self.patcher.set(LLMEngine, "__init__", lambda self: None)

    def tearDown(self):
        self.patcher.restore()

    def _set_gemini_response(self, filter_expression):
        self.patcher.set(
            LLMEngine, "analyze",
            lambda self, prompt: json.dumps({"filter_expression": filter_expression}),
        )

    def test_valid_gemini_filter_is_used_via_logs_insights(self):
        self._set_gemini_response('@message like "OutOfMemoryError"')
        captured = {}

        def _run_query(log_group, query_string, start, end):
            captured["log_group"] = log_group
            captured["query_string"] = query_string
            return [{"timestamp": start, "message": "OutOfMemoryError: heap space"}]

        self.patcher.set(lim.log_collector, "run_log_insights_query", _run_query)
        self.patcher.set(
            lim.log_collector, "fetch_ec2_log_events",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("flat fetch must not be called when a filter is available")),
        )

        raw_events, log_source, reason, sources, pre_filtered = lim._fetch_ec2_events(
            "i-0abc", _window(), tokens=["error"], report=_report(),
        )

        self.assertTrue(pre_filtered)
        self.assertEqual(log_source, "cloudwatch_logs")
        self.assertEqual(len(raw_events), 1)
        self.assertIn('@message like "OutOfMemoryError"', captured["query_string"])
        self.assertIn('@logStream = "i-0abc"', captured["query_string"])
        self.assertEqual(captured["log_group"], "/var/log/app")

    def test_invalid_gemini_filter_falls_back_to_literal_tokens_still_via_insights(self):
        # "|" is rejected by validate_filter_expression() - falls back to
        # build_fallback_filter(tokens), which still routes through Logs
        # Insights (never the old flat fetch) since the fallback is non-empty.
        self._set_gemini_response('@message like "x" | stats count()')
        captured = {}

        def _run_query(log_group, query_string, start, end):
            captured["query_string"] = query_string
            return []

        self.patcher.set(lim.log_collector, "run_log_insights_query", _run_query)

        raw_events, log_source, reason, sources, pre_filtered = lim._fetch_ec2_events(
            "i-0abc", _window(), tokens=["timeout"], report=_report(),
        )

        self.assertTrue(pre_filtered)
        self.assertIn('@message like "timeout"', captured["query_string"])

    def test_gemini_call_raising_falls_back_to_literal_tokens(self):
        def _boom(self, prompt):
            raise RuntimeError("gemini unavailable")

        self.patcher.set(LLMEngine, "analyze", _boom)
        captured = {}

        def _run_query(log_group, query_string, start, end):
            captured["query_string"] = query_string
            return []

        self.patcher.set(lim.log_collector, "run_log_insights_query", _run_query)

        raw_events, log_source, reason, sources, pre_filtered = lim._fetch_ec2_events(
            "i-0abc", _window(), tokens=["error", "timeout"], report=_report(),
        )

        self.assertTrue(pre_filtered)
        self.assertIn("@message like", captured["query_string"])

    def test_no_filter_available_falls_back_to_flat_fetch(self):
        # Gemini returns nothing usable AND tokens is empty -> no filter
        # at all -> must fall back to the ORIGINAL flat, unfiltered fetch
        # rather than running an empty/invalid query.
        self._set_gemini_response("")
        flat_fetch_calls = []

        def _flat_fetch(log_group, log_stream, start, end):
            flat_fetch_calls.append((log_group, log_stream))
            return [{"timestamp": start, "message": "anything"}]

        self.patcher.set(lim.log_collector, "fetch_ec2_log_events", _flat_fetch)
        self.patcher.set(
            lim.log_collector, "run_log_insights_query",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("insights must not run with no filter")),
        )

        raw_events, log_source, reason, sources, pre_filtered = lim._fetch_ec2_events(
            "i-0abc", _window(), tokens=[], report=_report(),
        )

        self.assertFalse(pre_filtered)
        self.assertEqual(flat_fetch_calls, [("/var/log/app", "i-0abc")])

    def test_insights_execution_failure_falls_back_to_flat_fetch(self):
        # A valid, validated filter exists, but EXECUTING the Insights
        # query fails (e.g. missing logs:StartQuery permission) - this
        # must fall back to the flat fetch and surface its REAL events,
        # not silently report "available, 0 events" as if the query had
        # run fine and found nothing (see LogInsightsUnavailableError's
        # docstring for why that distinction matters).
        self._set_gemini_response('@message like "OutOfMemoryError"')

        def _run_query(log_group, query_string, start, end):
            from collector.logs import LogInsightsUnavailableError
            raise LogInsightsUnavailableError("start_query failed: AccessDeniedException")

        flat_fetch_calls = []

        def _flat_fetch(log_group, log_stream, start, end):
            flat_fetch_calls.append((log_group, log_stream))
            return [{"timestamp": start, "message": "real event the Insights query never saw"}]

        self.patcher.set(lim.log_collector, "run_log_insights_query", _run_query)
        self.patcher.set(lim.log_collector, "fetch_ec2_log_events", _flat_fetch)

        raw_events, log_source, reason, sources, pre_filtered = lim._fetch_ec2_events(
            "i-0abc", _window(), tokens=["error"], report=_report(),
        )

        self.assertEqual(flat_fetch_calls, [("/var/log/app", "i-0abc")])
        self.assertEqual(len(raw_events), 1)
        self.assertEqual(raw_events[0]["message"], "real event the Insights query never saw")
        self.assertFalse(pre_filtered)
        self.assertEqual(sources[0]["events_found"], 1)

    def test_no_discovered_sources_returns_unavailable_without_calling_gemini(self):
        self.patcher.set(lim.log_collector, "discover_ec2_log_sources", lambda *a, **k: [])

        def _boom(self, prompt):
            raise AssertionError("must not call Gemini when there is no log source to query")

        self.patcher.set(LLMEngine, "analyze", _boom)

        raw_events, log_source, reason, sources, pre_filtered = lim._fetch_ec2_events(
            "i-0abc", _window(), tokens=["error"], report=_report(),
        )

        self.assertEqual(log_source, "unavailable")
        self.assertFalse(pre_filtered)
        self.assertEqual(raw_events, [])


class TestResolveEc2FilterExpression(unittest.TestCase):

    def setUp(self):
        self.patcher = _Patcher()
        self.patcher.set(LLMEngine, "__init__", lambda self: None)

    def tearDown(self):
        self.patcher.restore()

    def test_malformed_json_falls_back(self):
        self.patcher.set(LLMEngine, "analyze", lambda self, prompt: "not json at all")
        result = lim._resolve_ec2_filter_expression(_report(), ["error"], "EC2")
        self.assertEqual(result, '@message like "error"')

    def test_non_string_filter_field_falls_back(self):
        self.patcher.set(LLMEngine, "analyze", lambda self, prompt: json.dumps({"filter_expression": 12345}))
        result = lim._resolve_ec2_filter_expression(_report(), ["error"], "EC2")
        self.assertEqual(result, '@message like "error"')

    def test_disallowed_field_reference_falls_back(self):
        self.patcher.set(
            LLMEngine, "analyze",
            lambda self, prompt: json.dumps({"filter_expression": '@logStream like "x"'}),
        )
        result = lim._resolve_ec2_filter_expression(_report(), ["error"], "EC2")
        self.assertEqual(result, '@message like "error"')

    def test_no_tokens_and_no_gemini_proposal_returns_none(self):
        self.patcher.set(LLMEngine, "analyze", lambda self, prompt: json.dumps({"filter_expression": ""}))
        result = lim._resolve_ec2_filter_expression(_report(), [], "EC2")
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
