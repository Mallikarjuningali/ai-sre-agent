"""
Tests for analyzer/analyzer.py (issue #12 - zero prior test coverage).

LLMEngine's real __init__ requires GEMINI_API_KEY and talks to Gemini;
ContextBuilder/PromptBuilder/ReportWriter all touch output/ on disk - so
every test here patches the classes analyzer.py imports (not the real
ones) before constructing an Analyzer, then asserts against the mocks.
No real AWS or Gemini call is ever made.
"""
import json
import unittest
from unittest.mock import MagicMock, patch

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

import analyzer.analyzer as analyzer_mod
from analyzer.analyzer import Analyzer, _resource_eligibility, _invalid_report


def _make_analyzer():
    """Constructs a real Analyzer with every collaborator class patched
    to a MagicMock class, so __init__ never touches Gemini/disk - then
    returns (analyzer, mocked collaborator instances) for assertions."""
    with patch.object(analyzer_mod, "ContextBuilder") as MockBuilder, \
         patch.object(analyzer_mod, "PromptBuilder") as MockPrompt, \
         patch.object(analyzer_mod, "LLMEngine") as MockLLM, \
         patch.object(analyzer_mod, "ReportWriter") as MockReport:
        analyzer = Analyzer()
    return analyzer, {
        "builder": analyzer.builder,
        "prompt": analyzer.prompt,
        "llm": analyzer.llm,
        "report": analyzer.report,
    }


class TestResourceEligibility(unittest.TestCase):

    def test_ec2_running_is_eligible(self):
        context = {"resource_type": "EC2", "context": {"cloudwatch": {"State": "running"}}}
        self.assertEqual(_resource_eligibility(context), (True, "running"))

    def test_ec2_stopped_is_eligible(self):
        context = {"resource_type": "EC2", "context": {"cloudwatch": {"State": "stopped"}}}
        self.assertEqual(_resource_eligibility(context), (True, "stopped"))

    def test_ec2_terminated_is_not_eligible(self):
        context = {"resource_type": "EC2", "context": {"cloudwatch": {"State": "terminated"}}}
        eligible, state = _resource_eligibility(context)
        self.assertFalse(eligible)
        self.assertEqual(state, "terminated")

    def test_ec2_missing_state_is_not_eligible(self):
        context = {"resource_type": "EC2", "context": {"cloudwatch": {}}}
        eligible, state = _resource_eligibility(context)
        self.assertFalse(eligible)
        self.assertEqual(state, "unknown")

    def test_alb_active_is_eligible(self):
        context = {"resource_type": "Load Balancer", "context": {"state": "active"}}
        self.assertEqual(_resource_eligibility(context), (True, "active"))

    def test_alb_active_impaired_is_eligible(self):
        context = {"resource_type": "Load Balancer", "context": {"state": "active_impaired"}}
        self.assertEqual(_resource_eligibility(context), (True, "active_impaired"))

    def test_alb_provisioning_is_not_eligible(self):
        context = {"resource_type": "Load Balancer", "context": {"state": "provisioning"}}
        eligible, state = _resource_eligibility(context)
        self.assertFalse(eligible)
        self.assertEqual(state, "provisioning")

    def test_asg_is_always_eligible(self):
        context = {"resource_type": "Auto Scaling Group", "context": {}}
        self.assertEqual(_resource_eligibility(context), (True, "active"))


class TestInvalidReport(unittest.TestCase):

    def test_shape_has_no_rca_fields(self):
        report = _invalid_report(4, ValueError("boom"), "not json")
        self.assertTrue(report["analysis_failed"])
        self.assertIn("boom", report["error"])
        self.assertEqual(report["raw_response"], "not json")
        self.assertNotIn("summary", report)
        self.assertNotIn("root_cause", report)
        self.assertNotIn("severity", report)


class TestAnalyzeWithRetries(unittest.TestCase):

    def setUp(self):
        self.analyzer, self.mocks = _make_analyzer()
        self.sleep_patch = patch.object(analyzer_mod.time, "sleep")
        self.mock_sleep = self.sleep_patch.start()
        self.addCleanup(self.sleep_patch.stop)

    def test_success_on_first_attempt_no_retries(self):
        self.mocks["llm"].analyze.return_value = json.dumps({"summary": "ok"})

        report, succeeded, retry_count = self.analyzer._analyze_with_retries(
            "prompt", "i-1", max_retries=3, initial_delay=1,
        )

        self.assertTrue(succeeded)
        self.assertEqual(report, {"summary": "ok"})
        self.assertEqual(retry_count, 0)
        self.mock_sleep.assert_not_called()

    def test_raw_call_exception_retries_then_succeeds(self):
        self.mocks["llm"].analyze.side_effect = [
            Exception("Throttling"),
            json.dumps({"summary": "ok"}),
        ]

        report, succeeded, retry_count = self.analyzer._analyze_with_retries(
            "prompt", "i-1", max_retries=3, initial_delay=1,
        )

        self.assertTrue(succeeded)
        self.assertEqual(retry_count, 1)
        self.mock_sleep.assert_called_once_with(1)

    def test_unparsable_json_is_treated_as_retry_not_accepted(self):
        """issue #6 regression: an unparsable response used to be
        accepted as if it were a valid report - it must now retry
        exactly like a raised exception."""
        self.mocks["llm"].analyze.side_effect = [
            "not valid json {{{",
            json.dumps({"summary": "ok"}),
        ]

        report, succeeded, retry_count = self.analyzer._analyze_with_retries(
            "prompt", "i-1", max_retries=3, initial_delay=1,
        )

        self.assertTrue(succeeded)
        self.assertEqual(report, {"summary": "ok"})
        self.assertEqual(retry_count, 1)

    def test_exponential_backoff_delay_doubles(self):
        self.mocks["llm"].analyze.side_effect = Exception("fail")

        self.analyzer._analyze_with_retries("prompt", "i-1", max_retries=3, initial_delay=2)

        self.assertEqual(
            [call.args[0] for call in self.mock_sleep.call_args_list],
            [2, 4],
        )

    def test_all_attempts_fail_returns_invalid_report_not_succeeded(self):
        self.mocks["llm"].analyze.side_effect = Exception("permanent failure")

        report, succeeded, retry_count = self.analyzer._analyze_with_retries(
            "prompt", "i-1", max_retries=3, initial_delay=1,
        )

        self.assertFalse(succeeded)
        self.assertTrue(report["analysis_failed"])
        self.assertEqual(retry_count, 3)
        # No sleep after the final attempt - nothing left to wait for.
        self.assertEqual(self.mock_sleep.call_count, 2)


class TestRun(unittest.TestCase):

    def setUp(self):
        self.analyzer, self.mocks = _make_analyzer()
        self.mocks["prompt"].load_context.return_value = {"instance_id": "i-1"}
        self.mocks["prompt"].build_prompt.return_value = "the prompt"
        self.mocks["llm"].analyze.return_value = json.dumps({"summary": "ok"})

    def test_resource_id_scopes_to_run_for_resource(self):
        self.analyzer.run("i-1.json", resource_id="i-1", run_id="run-1")

        self.mocks["builder"].run_for_resource.assert_called_once_with("i-1", run_id="run-1")
        self.mocks["builder"].run.assert_not_called()

    def test_no_resource_id_runs_full_builder(self):
        self.analyzer.run("i-1.json", run_id="run-1")

        self.mocks["builder"].run.assert_called_once_with(run_id="run-1")
        self.mocks["builder"].run_for_resource.assert_not_called()

    def test_saves_report_under_instance_id_from_context(self):
        self.analyzer.run("i-1.json")

        self.mocks["report"].save.assert_called_once_with("i-1", {"summary": "ok"})

    def test_on_progress_callback_receives_expected_stages(self):
        progress_calls = []
        self.analyzer.run("i-1.json", on_progress=lambda *a: progress_calls.append(a))

        stages = [call[0] for call in progress_calls]
        self.assertIn("BUILDING_CONTEXT", stages)
        self.assertIn("RUNNING_AI_ANALYSIS", stages)
        self.assertIn("GENERATING_RCA", stages)


class TestRunAll(unittest.TestCase):

    def setUp(self):
        self.analyzer, self.mocks = _make_analyzer()
        self.archive_patch = patch.object(analyzer_mod, "archive_current_run")
        self.export_patch = patch.object(analyzer_mod, "export_dashboard_feed")
        self.path_patch = patch.object(analyzer_mod, "Path")
        self.sleep_patch = patch.object(analyzer_mod.time, "sleep")
        self.mock_archive = self.archive_patch.start()
        self.mock_export = self.export_patch.start()
        self.mock_path_cls = self.path_patch.start()
        self.mock_sleep = self.sleep_patch.start()
        self.addCleanup(self.archive_patch.stop)
        self.addCleanup(self.export_patch.stop)
        self.addCleanup(self.path_patch.stop)
        self.addCleanup(self.sleep_patch.stop)

    def _set_context_files(self, names):
        fake_files = []
        for name in names:
            fake = MagicMock()
            fake.name = name
            fake_files.append(fake)
        self.mock_path_cls.return_value.glob.return_value = fake_files

    def test_ineligible_resource_is_skipped_not_analyzed(self):
        self._set_context_files(["i-1.json"])
        self.mocks["prompt"].load_context.return_value = {
            "instance_id": "i-1", "resource_type": "EC2",
            "context": {"cloudwatch": {"State": "terminated"}},
        }

        self.analyzer.run_all(run_id="run-1")

        self.mocks["llm"].analyze.assert_not_called()
        self.mocks["report"].save.assert_not_called()

    def test_eligible_resource_is_analyzed_and_saved(self):
        self._set_context_files(["i-1.json"])
        self.mocks["prompt"].load_context.return_value = {
            "instance_id": "i-1", "resource_type": "EC2",
            "context": {"cloudwatch": {"State": "running"}},
        }
        self.mocks["prompt"].build_prompt.return_value = "the prompt"
        self.mocks["llm"].analyze.return_value = json.dumps({"summary": "ok"})

        self.analyzer.run_all(run_id="run-1")

        self.mocks["report"].save.assert_called_once_with("i-1", {"summary": "ok"})

    def test_archive_and_export_are_called_once(self):
        self._set_context_files([])

        self.analyzer.run_all(run_id="run-1")

        self.mock_archive.assert_called_once()
        self.mock_export.assert_called_once()

    def test_dashboard_export_failure_does_not_crash_run_all(self):
        self._set_context_files([])
        self.mock_export.side_effect = Exception("disk full")

        try:
            self.analyzer.run_all(run_id="run-1")
        except Exception as exc:  # pragma: no cover - failure path for the assertion below
            self.fail(f"run_all() must swallow dashboard export failures, raised: {exc}")

    def test_final_on_progress_call_is_100_percent(self):
        self._set_context_files([])
        progress_calls = []

        self.analyzer.run_all(run_id="run-1", on_progress=lambda *a: progress_calls.append(a))

        self.assertEqual(progress_calls[-1], ("PUBLISHING_DASHBOARD", 100))


if __name__ == "__main__":
    unittest.main()
