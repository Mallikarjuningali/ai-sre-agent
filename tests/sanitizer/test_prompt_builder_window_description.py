"""
Tests for llm/prompt_builder.py's dynamic H-window description. Before
this, build_prompt() always told Gemini "previous one hour, sampled every
five minutes" no matter what window/period a Single Resource
Investigation custom time window (utils/time_window.py) actually used -
these tests confirm the sentence now reflects the real span/period found
in the context's own metric history, for both the short-window (bare
"HH:MM") and multi-day (date-qualified "DD-Mon HH:MM") cases.
"""
import unittest

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

from llm.prompt_builder import PromptBuilder


def _context(history, resource_id="i-test"):
    return {
        "instance_id": resource_id,
        "resource_type": "EC2",
        "context": {
            "resource_type": "EC2",
            "cloudwatch": {
                "State": "running",
                "MetricTrends": {"CPU": {"U": "%", "H": history}},
            },
        },
    }


class TestDescribeHistoryWindow(unittest.TestCase):

    def setUp(self):
        self.builder = PromptBuilder()

    def test_default_one_hour_five_minute_window(self):
        history = [
            ["13:00", 1.0], ["13:05", 2.0], ["13:10", 3.0], ["13:15", 4.0],
        ]
        description = self.builder._describe_history_window(_context(history))

        self.assertIn("5 minutes", description)
        self.assertIn("15 minutes", description)  # span: 13:00 -> 13:15
        self.assertIn("4 points", description)
        self.assertNotIn("previous one hour", description)

    def test_custom_window_three_hours_fifteen_minute_period(self):
        history = [["13:00", 1.0], ["13:15", 2.0], ["13:30", 3.0]]
        description = self.builder._describe_history_window(_context(history))

        self.assertIn("15 minutes", description)
        self.assertIn("30 minutes", description)

    def test_multi_day_window_describes_days_and_date_aware_format(self):
        history = [
            ["01-Dec 08:00", 1.0],
            ["08-Dec 08:00", 2.0],
            ["15-Dec 08:00", 3.0],
        ]
        description = self.builder._describe_history_window(_context(history))

        self.assertIn("14 days", description)  # span: 01-Dec -> 15-Dec
        self.assertIn("7 days", description)  # period between points
        self.assertIn("DD-Mon HH:MM", description)

    def test_single_point_falls_back_to_generic_description(self):
        history = [["13:00", 1.0]]
        description = self.builder._describe_history_window(_context(history))

        self.assertIn("actually collected", description)

    def test_no_history_anywhere_falls_back_to_generic_description(self):
        context = {"instance_id": "i-test", "resource_type": "EC2", "context": {}}
        description = self.builder._describe_history_window(context)

        self.assertIn("actually collected", description)

    def test_build_prompt_embeds_the_dynamic_description(self):
        history = [["13:00", 1.0], ["13:05", 2.0]]
        prompt = self.builder.build_prompt(_context(history))

        self.assertNotIn("previous one hour, sampled", prompt)
        self.assertIn("5 minutes", prompt)


if __name__ == "__main__":
    unittest.main()
