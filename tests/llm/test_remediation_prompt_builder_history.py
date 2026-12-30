"""
Tests for llm/remediation_prompt_builder.py's repeat-action awareness
(`history` parameter / _format_history()) - added after a human reviewer
flagged the real risk of Gemini blindly re-proposing a remediation
action that was already tried for this same investigation and didn't
resolve the issue. These tests confirm the rendered prompt actually
surfaces that history, and that malformed/empty history never breaks
prompt construction.
"""
import unittest

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

from llm.remediation_prompt_builder import RemediationPromptBuilder


def _report():
    return {"summary": "disk full", "root_cause": "log volume exhausted /var", "evidence": []}


class TestFormatHistory(unittest.TestCase):

    def setUp(self):
        self.builder = RemediationPromptBuilder()

    def test_empty_history_renders_none(self):
        self.assertEqual(self.builder._format_history([]), "(none)")

    def test_no_action_records_are_skipped(self):
        history = [{"action": None, "params": {}, "reason": "nothing fit", "status": "proposed"}]
        self.assertEqual(self.builder._format_history(history), "(none)")

    def test_executed_action_is_rendered_with_outcome(self):
        history = [{
            "action": "restart_service", "params": {"service_name": "nginx.service"},
            "reason": "nginx was the failing process", "status": "executed",
            "execution_result": {"status": "Success"},
        }]
        rendered = self.builder._format_history(history)
        self.assertIn("restart_service", rendered)
        self.assertIn("nginx.service", rendered)
        self.assertIn("status=executed", rendered)
        self.assertIn("result_status=Success", rendered)

    def test_malformed_entry_does_not_raise(self):
        history = [{"action": "restart_service"}]  # missing params/reason/status/execution_result
        self.builder._format_history(history)  # must not raise


class TestBuildPromptIncludesHistory(unittest.TestCase):

    def setUp(self):
        self.builder = RemediationPromptBuilder()

    def test_prompt_includes_history_section_header(self):
        prompt = self.builder.build_prompt(_report(), "EC2")
        self.assertIn("PREVIOUSLY TRIED ACTIONS", prompt)
        self.assertIn("(none)", prompt)

    def test_prompt_surfaces_a_prior_failed_attempt(self):
        history = [{
            "action": "clear_disk_space", "params": {"recipe": "vacuum_journal"},
            "reason": "disk was full", "status": "executed",
            "execution_result": {"status": "Success"},
        }]
        prompt = self.builder.build_prompt(_report(), "EC2", history=history)
        self.assertIn("clear_disk_space", prompt)
        self.assertIn("vacuum_journal", prompt)

    def test_none_history_does_not_raise(self):
        self.builder.build_prompt(_report(), "EC2", history=None)  # must not raise


if __name__ == "__main__":
    unittest.main()
