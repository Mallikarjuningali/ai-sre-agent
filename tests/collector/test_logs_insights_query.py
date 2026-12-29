"""
Tests for collector/logs.py::run_log_insights_query()/_parse_insights_results() -
the CloudWatch Logs Insights execution path for the optional Log
Investigation feature's Gemini-targeted query. Query text itself is
built/validated elsewhere (utils/log_insights_query.py); this module
only ever runs an already-built query string and parses the result
rows - these tests mock boto3's logs_client entirely, no real AWS call.
"""
import unittest
from datetime import datetime, UTC
from unittest.mock import MagicMock

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

from botocore.exceptions import ClientError

import collector.logs as logs_mod


def _client_error(operation):
    return ClientError({"Error": {"Code": "Throttling", "Message": "Rate exceeded"}}, operation)


def _row(message, timestamp):
    return [{"field": "@timestamp", "value": timestamp}, {"field": "@message", "value": message}]


class TestRunLogInsightsQuery(unittest.TestCase):

    def setUp(self):
        self._orig_logs_client = logs_mod.logs_client
        self._orig_sleep = logs_mod.time.sleep
        logs_mod.logs_client = MagicMock()
        logs_mod.time.sleep = lambda seconds: None  # never actually wait in tests

    def tearDown(self):
        logs_mod.logs_client = self._orig_logs_client
        logs_mod.time.sleep = self._orig_sleep

    def test_complete_on_first_poll_returns_parsed_events(self):
        logs_mod.logs_client.start_query.return_value = {"queryId": "q-1"}
        logs_mod.logs_client.get_query_results.return_value = {
            "status": "Complete",
            "results": [_row("boom", "2026-12-23 14:30:00.123")],
        }

        events = logs_mod.run_log_insights_query(
            "my-log-group", "fields @timestamp, @message | filter @message like \"boom\"",
            datetime(2026, 12, 23, 14, 0, tzinfo=UTC), datetime(2026, 12, 23, 15, 0, tzinfo=UTC),
        )

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["message"], "boom")
        self.assertEqual(events[0]["timestamp"], datetime(2026, 12, 23, 14, 30, 0, 123000, tzinfo=UTC))

    def test_start_query_exception_raises_unavailable(self):
        logs_mod.logs_client.start_query.side_effect = _client_error("StartQuery")

        with self.assertRaises(logs_mod.LogInsightsUnavailableError):
            logs_mod.run_log_insights_query(
                "my-log-group", "fields @timestamp, @message | filter @message like \"boom\"",
                datetime(2026, 12, 23, 14, 0, tzinfo=UTC), datetime(2026, 12, 23, 15, 0, tzinfo=UTC),
            )

    def test_no_query_id_raises_unavailable(self):
        logs_mod.logs_client.start_query.return_value = {}

        with self.assertRaises(logs_mod.LogInsightsUnavailableError):
            logs_mod.run_log_insights_query(
                "my-log-group", "query", datetime(2026, 12, 23, 14, 0, tzinfo=UTC), datetime(2026, 12, 23, 15, 0, tzinfo=UTC),
            )

    def test_get_query_results_exception_raises_unavailable(self):
        logs_mod.logs_client.start_query.return_value = {"queryId": "q-1"}
        logs_mod.logs_client.get_query_results.side_effect = _client_error("GetQueryResults")

        with self.assertRaises(logs_mod.LogInsightsUnavailableError):
            logs_mod.run_log_insights_query(
                "my-log-group", "query", datetime(2026, 12, 23, 14, 0, tzinfo=UTC), datetime(2026, 12, 23, 15, 0, tzinfo=UTC),
            )

    def test_failed_status_raises_unavailable(self):
        logs_mod.logs_client.start_query.return_value = {"queryId": "q-1"}
        logs_mod.logs_client.get_query_results.return_value = {"status": "Failed", "results": []}

        with self.assertRaises(logs_mod.LogInsightsUnavailableError):
            logs_mod.run_log_insights_query(
                "my-log-group", "query", datetime(2026, 12, 23, 14, 0, tzinfo=UTC), datetime(2026, 12, 23, 15, 0, tzinfo=UTC),
            )

    def test_running_then_complete_returns_results(self):
        logs_mod.logs_client.start_query.return_value = {"queryId": "q-1"}
        logs_mod.logs_client.get_query_results.side_effect = [
            {"status": "Running", "results": []},
            {"status": "Running", "results": []},
            {"status": "Complete", "results": [_row("done", "2026-12-23 14:45:00.000")]},
        ]

        events = logs_mod.run_log_insights_query(
            "my-log-group", "query", datetime(2026, 12, 23, 14, 0, tzinfo=UTC), datetime(2026, 12, 23, 15, 0, tzinfo=UTC),
        )

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["message"], "done")

    def test_timeout_stops_query_and_raises_unavailable(self):
        logs_mod.logs_client.start_query.return_value = {"queryId": "q-1"}
        logs_mod.logs_client.get_query_results.return_value = {"status": "Running", "results": []}

        with self.assertRaises(logs_mod.LogInsightsUnavailableError):
            logs_mod.run_log_insights_query(
                "my-log-group", "query", datetime(2026, 12, 23, 14, 0, tzinfo=UTC), datetime(2026, 12, 23, 15, 0, tzinfo=UTC),
                poll_timeout=0,  # expires immediately - the while loop body never runs
            )

        logs_mod.logs_client.stop_query.assert_called_once_with(queryId="q-1")

    def test_start_query_uses_epoch_seconds_not_milliseconds(self):
        logs_mod.logs_client.start_query.return_value = {"queryId": "q-1"}
        logs_mod.logs_client.get_query_results.return_value = {"status": "Complete", "results": []}

        start_dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        end_dt = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
        logs_mod.run_log_insights_query("my-log-group", "query", start_dt, end_dt)

        call_kwargs = logs_mod.logs_client.start_query.call_args.kwargs
        self.assertEqual(call_kwargs["startTime"], int(start_dt.timestamp()))
        self.assertEqual(call_kwargs["endTime"], int(end_dt.timestamp()))
        # Sanity: seconds, not the x1000 filter_log_events()/milliseconds shape.
        self.assertLess(call_kwargs["endTime"], 10_000_000_000)


class TestParseInsightsResults(unittest.TestCase):

    def test_skips_row_missing_message(self):
        rows = [[{"field": "@timestamp", "value": "2026-12-23 14:30:00.000"}]]
        self.assertEqual(logs_mod._parse_insights_results(rows), [])

    def test_skips_row_with_unparseable_timestamp(self):
        rows = [_row("boom", "not-a-timestamp")]
        self.assertEqual(logs_mod._parse_insights_results(rows), [])

    def test_parses_multiple_rows(self):
        rows = [
            _row("first", "2026-12-23 14:00:00.000"),
            _row("second", "2026-12-23 14:05:00.500"),
        ]
        events = logs_mod._parse_insights_results(rows)
        self.assertEqual([e["message"] for e in events], ["first", "second"])


if __name__ == "__main__":
    unittest.main()
