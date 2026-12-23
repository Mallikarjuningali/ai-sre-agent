"""
Tests for analyzer/analyzer.py's retry/parse-failure handling (issue #6).

Before this fix:
  * run() (single-resource) never retried a failed Gemini call at all,
    while run_all() (Full Investigation) retried up to MAX_RETRIES times
    with exponential backoff - an asymmetric policy for what should be
    the same operation.
  * BOTH run() and run_all() treated an unparsable Gemini response as a
    "successful" report (just {"raw_response": <text>}), rather than
    retrying it or flagging the failure - a malformed/truncated response
    was silently persisted and surfaced as if the RCA had actually
    completed.

After this fix, both paths share Analyzer._analyze_with_retries(), which
treats a JSON parse failure exactly like a raised exception (retryable),
and returns an explicitly-flagged {"analysis_failed": True, ...} report
only after every attempt has failed - never the old silent shape.

time.sleep is patched throughout so this suite runs in well under a
second despite exercising the real exponential-backoff loop.
"""
import json
import time
import unittest
from unittest.mock import MagicMock, patch

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path + datetime.UTC shim

from analyzer.analyzer import Analyzer, _invalid_report
from config.settings import MAX_RETRIES, INITIAL_RETRY_DELAY


def _analyzer_with_mock_llm():
    """A bare Analyzer with a mocked LLM and nothing else constructed -
    _analyze_with_retries() only ever touches self.llm, so there's no
    need to build (or stub the construction of) ContextBuilder/
    PromptBuilder/ReportWriter/the real LLMEngine for these tests."""
    analyzer = Analyzer.__new__(Analyzer)
    analyzer.llm = MagicMock()
    return analyzer


class TestAnalyzeWithRetries(unittest.TestCase):

    def setUp(self):
        self._sleep_patch = patch("analyzer.analyzer.time.sleep")
        self.mock_sleep = self._sleep_patch.start()

    def tearDown(self):
        self._sleep_patch.stop()

    def test_succeeds_on_first_attempt_no_retry(self):
        analyzer = _analyzer_with_mock_llm()
        analyzer.llm.analyze.return_value = json.dumps({"severity": "HIGH"})

        report, succeeded, retry_count = analyzer._analyze_with_retries("prompt", "i-0abc")

        self.assertTrue(succeeded)
        self.assertEqual(report, {"severity": "HIGH"})
        self.assertEqual(retry_count, 0)
        self.assertEqual(analyzer.llm.analyze.call_count, 1)
        self.mock_sleep.assert_not_called()

    def test_unparsable_response_is_retried_not_silently_accepted(self):
        # The exact regression this issue is about: attempt 1 returns
        # non-JSON garbage: this must NOT be accepted as a "successful"
        # {"raw_response": ...} report - it must be retried.
        analyzer = _analyzer_with_mock_llm()
        analyzer.llm.analyze.side_effect = ["not json at all", json.dumps({"severity": "LOW"})]

        report, succeeded, retry_count = analyzer._analyze_with_retries("prompt", "i-0abc")

        self.assertTrue(succeeded)
        self.assertEqual(report, {"severity": "LOW"})
        self.assertEqual(retry_count, 1)
        self.assertEqual(analyzer.llm.analyze.call_count, 2)
        self.mock_sleep.assert_called_once_with(INITIAL_RETRY_DELAY)

    def test_raw_call_exception_is_retried(self):
        analyzer = _analyzer_with_mock_llm()
        analyzer.llm.analyze.side_effect = [RuntimeError("gemini boom"), json.dumps({"severity": "LOW"})]

        report, succeeded, retry_count = analyzer._analyze_with_retries("prompt", "i-0abc")

        self.assertTrue(succeeded)
        self.assertEqual(retry_count, 1)

    def test_exhausting_all_retries_with_parse_failures_returns_flagged_invalid_report(self):
        analyzer = _analyzer_with_mock_llm()
        analyzer.llm.analyze.return_value = "still not json"

        report, succeeded, retry_count = analyzer._analyze_with_retries("prompt", "i-0abc")

        self.assertFalse(succeeded)
        self.assertEqual(retry_count, MAX_RETRIES)
        self.assertEqual(analyzer.llm.analyze.call_count, MAX_RETRIES)
        # Never the old misleading shape - explicitly flagged, and
        # missing every field a real report has, so every existing
        # downstream "has this resource got a completed RCA?" guard
        # (api/follow_up_manager.py, api/log_investigation_manager.py)
        # correctly treats it as not ready.
        self.assertTrue(report.get("analysis_failed"))
        for key in ("severity", "summary", "root_cause", "confidence"):
            self.assertNotIn(key, report)
        self.assertEqual(report["raw_response"], "still not json")
        self.assertIn("error", report)

    def test_exhausting_all_retries_with_raw_exceptions_returns_flagged_invalid_report(self):
        analyzer = _analyzer_with_mock_llm()
        analyzer.llm.analyze.side_effect = RuntimeError("gemini permanently down")

        report, succeeded, retry_count = analyzer._analyze_with_retries("prompt", "i-0abc")

        self.assertFalse(succeeded)
        self.assertEqual(retry_count, MAX_RETRIES)
        self.assertTrue(report.get("analysis_failed"))
        self.assertIn("gemini permanently down", report["error"])
        self.assertIsNone(report["raw_response"])  # never even got a response to parse

    def test_backoff_delays_double_each_retry(self):
        analyzer = _analyzer_with_mock_llm()
        analyzer.llm.analyze.side_effect = RuntimeError("down")

        analyzer._analyze_with_retries("prompt", "i-0abc")

        expected_delays = [INITIAL_RETRY_DELAY * (2 ** i) for i in range(MAX_RETRIES - 1)]
        actual_delays = [call.args[0] for call in self.mock_sleep.call_args_list]
        self.assertEqual(actual_delays, expected_delays)

    def test_invalid_report_helper_shape(self):
        report = _invalid_report(MAX_RETRIES, ValueError("boom"), "raw text")
        self.assertEqual(report["analysis_failed"], True)
        self.assertEqual(report["raw_response"], "raw text")
        self.assertIn("boom", report["error"])
        self.assertIn(str(MAX_RETRIES), report["error"])


class TestRunSingleResourceRetryParity(unittest.TestCase):
    """run() (single-resource investigation) used to have zero retry at
    all - these confirm it now shares the exact same retry/parse-failure
    policy as run_all(), via _analyze_with_retries()."""

    def _analyzer(self):
        analyzer = Analyzer.__new__(Analyzer)
        analyzer.llm = MagicMock()
        analyzer.builder = MagicMock()
        analyzer.prompt = MagicMock()
        analyzer.prompt.load_context.return_value = {"instance_id": "i-0abc"}
        analyzer.prompt.build_prompt.return_value = "prompt"
        analyzer.report = MagicMock()
        return analyzer

    def setUp(self):
        self._sleep_patch = patch("analyzer.analyzer.time.sleep")
        self._sleep_patch.start()

    def tearDown(self):
        self._sleep_patch.stop()

    def test_run_now_retries_a_failed_call_instead_of_giving_up_immediately(self):
        analyzer = self._analyzer()
        analyzer.llm.analyze.side_effect = [RuntimeError("boom"), json.dumps({"severity": "HIGH"})]

        report = analyzer.run("i-0abc.json")

        self.assertEqual(report, {"severity": "HIGH"})
        self.assertEqual(analyzer.llm.analyze.call_count, 2)

    def test_run_saves_flagged_invalid_report_after_exhausting_retries(self):
        analyzer = self._analyzer()
        analyzer.llm.analyze.return_value = "not json"

        report = analyzer.run("i-0abc.json")

        self.assertTrue(report.get("analysis_failed"))
        analyzer.report.save.assert_called_once_with("i-0abc", report)


class TestRunAllSummaryAccounting(unittest.TestCase):
    """run_all()'s ExecutionSummary must reflect a parse-failure-exhausted
    resource as failed, not successful - and must now persist the
    flagged invalid report (previously nothing was saved at all when
    every attempt failed, silently leaving a stale prior report, if any,
    looking current)."""

    def _analyzer_with_one_eligible_resource(self, tmp_path, analyze_return):
        import analyzer.analyzer as analyzer_mod

        context_dir = tmp_path / "output" / "context"
        context_dir.mkdir(parents=True)
        (context_dir / "i-0abc.json").write_text(json.dumps({
            "instance_id": "i-0abc", "resource_type": "EC2",
            "context": {"cloudwatch": {"State": "running"}},
        }))

        analyzer = Analyzer.__new__(Analyzer)
        analyzer.llm = MagicMock()
        analyzer.builder = MagicMock()
        analyzer.prompt = MagicMock()
        analyzer.prompt.load_context.return_value = {
            "instance_id": "i-0abc", "resource_type": "EC2",
            "context": {"cloudwatch": {"State": "running"}},
        }
        analyzer.prompt.build_prompt.return_value = "prompt"
        analyzer.report = MagicMock()

        if isinstance(analyze_return, Exception):
            analyzer.llm.analyze.side_effect = analyze_return
        else:
            analyzer.llm.analyze.return_value = analyze_return

        return analyzer, analyzer_mod

    def setUp(self):
        self._sleep_patch = patch("analyzer.analyzer.time.sleep")
        self._sleep_patch.start()
        self._request_delay_patch = patch("analyzer.analyzer.REQUEST_DELAY", 0)
        self._request_delay_patch.start()

    def tearDown(self):
        self._sleep_patch.stop()
        self._request_delay_patch.stop()

    def test_persistent_parse_failure_counts_as_failed_and_saves_invalid_report(self):
        import tempfile
        from pathlib import Path as _Path

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = _Path(tmp)
            analyzer, analyzer_mod = self._analyzer_with_one_eligible_resource(tmp_path, "not json")

            orig_cwd = _Path.cwd()
            import os
            os.chdir(tmp_path)
            try:
                with patch.object(analyzer_mod, "ExecutionSummary") as MockSummary, \
                     patch.object(analyzer_mod, "export_dashboard_feed"), \
                     patch.object(analyzer_mod, "archive_current_run"):
                    summary = MockSummary.return_value
                    summary.skipped = 0
                    summary.successful = 0
                    summary.failed = 0
                    summary.retries = 0
                    summary.instances_analyzed = 0
                    summary.reports_generated = 0
                    summary.skipped_resources = []

                    analyzer.run_all(run_id="run_1")

                    self.assertEqual(summary.failed, 1)
                    self.assertEqual(summary.successful, 0)
                    self.assertEqual(summary.retries, MAX_RETRIES)
                    analyzer.report.save.assert_called_once()
                    saved_report = analyzer.report.save.call_args.args[1]
                    self.assertTrue(saved_report.get("analysis_failed"))
            finally:
                os.chdir(orig_cwd)


if __name__ == "__main__":
    unittest.main()
