"""
Tests for context/log_evidence_builder.py::build_evidence_package()'s
pre_filtered_relevant flag - added so the Gemini-targeted CloudWatch
Logs Insights path (api/log_investigation_manager.py) doesn't have its
own, already-relevant results silently dropped by this module's
separate, literal-keyword relevance filter, which only knows about
terms matched against the RCA's own wording.
"""
import unittest
from datetime import datetime, UTC

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

from context.log_evidence_builder import build_evidence_package


def _report():
    return {
        "severity": "HIGH", "summary": "CPU spiked",
        "root_cause": "a runaway process", "evidence": [],
    }


def _event(message, minute):
    return {"timestamp": datetime(2026, 12, 23, 14, minute, 0, tzinfo=UTC), "message": message}


class TestPreFilteredRelevant(unittest.TestCase):

    def _window(self):
        return {
            "incident_time": None,
            "start": datetime(2026, 12, 23, 14, 0, tzinfo=UTC).isoformat(),
            "end": datetime(2026, 12, 23, 15, 0, tzinfo=UTC).isoformat(),
            "confidence": "derived",
        }

    def test_default_behavior_still_drops_events_matching_no_literal_token(self):
        # A line Gemini-style search would find (it names the actual
        # runaway process) but that contains none of
        # _select_relevance_categories()'s own literal substrings for a
        # report whose text never says "memory"/"oom"/etc - without the
        # flag, this is the EXISTING, unchanged behavior: it gets dropped.
        events = [_event("heap space exhausted, invoking process reaper", 5)]
        window = self._window()

        package = build_evidence_package(
            resource_id="i-1", resource_type="EC2", log_source="cloudwatch_logs",
            requested_window=window, analyzed_window=window,
            raw_events=events, report=_report(),
        )

        self.assertEqual(package["relevant_events"], 0)

    def test_pre_filtered_relevant_keeps_events_with_no_literal_token_match(self):
        events = [_event("heap space exhausted, invoking process reaper", 5)]
        window = self._window()

        package = build_evidence_package(
            resource_id="i-1", resource_type="EC2", log_source="cloudwatch_logs",
            requested_window=window, analyzed_window=window,
            raw_events=events, report=_report(),
            pre_filtered_relevant=True,
        )

        self.assertEqual(package["relevant_events"], 1)
        self.assertEqual(package["patterns"][0]["examples"], ["heap space exhausted, invoking process reaper"])

    def test_pre_filtered_relevant_still_respects_time_window(self):
        in_window = _event("heap space exhausted", 5)
        out_of_window = {"timestamp": datetime(2026, 12, 23, 20, 0, tzinfo=UTC), "message": "heap space exhausted"}
        window = self._window()

        package = build_evidence_package(
            resource_id="i-1", resource_type="EC2", log_source="cloudwatch_logs",
            requested_window=window, analyzed_window=window,
            raw_events=[in_window, out_of_window], report=_report(),
            pre_filtered_relevant=True,
        )

        self.assertEqual(package["total_events"], 2)
        self.assertEqual(package["relevant_events"], 1)

    def test_pre_filtered_relevant_still_bounded_by_max_relevant_events(self):
        from config.settings import LOG_MAX_RELEVANT_EVENTS

        events = [_event(f"error {i}", i % 59) for i in range(LOG_MAX_RELEVANT_EVENTS + 50)]
        window = self._window()

        package = build_evidence_package(
            resource_id="i-1", resource_type="EC2", log_source="cloudwatch_logs",
            requested_window=window, analyzed_window=window,
            raw_events=events, report=_report(),
            pre_filtered_relevant=True,
        )

        self.assertLessEqual(package["relevant_events"], LOG_MAX_RELEVANT_EVENTS)
        self.assertTrue(any("relevant events" in note for note in package["limitations"]))


if __name__ == "__main__":
    unittest.main()
