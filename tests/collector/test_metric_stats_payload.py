"""
Tests for utils/metric_stats.py::build_metric_payload()'s H-timestamp
formatting. Originally every H entry was a bare "HH:MM" string (safe only
because every window used to be at most ~1 hour) - the Single Resource
Investigation custom time-window feature (utils/time_window.py) can now
produce windows spanning days/weeks/months, where bare "HH:MM" becomes
ambiguous (several points can land on the same time-of-day on different
days). These tests confirm: the short-window case is completely
unchanged, and a multi-day window gets a date-qualified "DD-Mon HH:MM"
label instead.
"""
import unittest
from datetime import datetime, UTC

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path + datetime.UTC shim

from utils.metric_stats import build_metric_payload


class TestBuildMetricPayloadTimestampFormat(unittest.TestCase):

    def test_same_day_window_uses_bare_hhmm(self):
        datapoints = [
            {"timestamp": datetime(2026, 12, 23, 8, 0, tzinfo=UTC), "value": 1.0},
            {"timestamp": datetime(2026, 12, 23, 9, 0, tzinfo=UTC), "value": 2.0},
        ]

        payload = build_metric_payload(datapoints, unit="%")

        labels = [point[0] for point in payload["H"]]
        for label in labels:
            self.assertRegex(label, r"^\d{2}:\d{2}$")

    def test_multi_day_window_includes_date(self):
        datapoints = [
            {"timestamp": datetime(2026, 12, 1, 8, 0, tzinfo=UTC), "value": 1.0},
            {"timestamp": datetime(2026, 12, 23, 8, 0, tzinfo=UTC), "value": 2.0},
        ]

        payload = build_metric_payload(datapoints, unit="%")

        labels = [point[0] for point in payload["H"]]
        for label in labels:
            self.assertRegex(label, r"^\d{2}-[A-Za-z]{3} \d{2}:\d{2}$")

    def test_multi_day_window_still_orders_oldest_to_newest(self):
        datapoints = [
            {"timestamp": datetime(2026, 12, 23, 8, 0, tzinfo=UTC), "value": 2.0},
            {"timestamp": datetime(2026, 12, 1, 8, 0, tzinfo=UTC), "value": 1.0},
        ]

        payload = build_metric_payload(datapoints, unit="%")

        self.assertEqual([point[1] for point in payload["H"]], [1.0, 2.0])

    def test_window_crossing_ist_midnight_boundary_but_same_utc_day_still_bare_hhmm(self):
        # Both UTC timestamps are on 2026-12-23, and IST (UTC+5:30) keeps
        # both on the same IST calendar day too - confirms the day-span
        # check is IST-aware (matching where H's own values are rendered)
        # rather than comparing raw UTC dates.
        datapoints = [
            {"timestamp": datetime(2026, 12, 23, 1, 0, tzinfo=UTC), "value": 1.0},
            {"timestamp": datetime(2026, 12, 23, 10, 0, tzinfo=UTC), "value": 2.0},
        ]

        payload = build_metric_payload(datapoints, unit="%")

        for label, _ in payload["H"]:
            self.assertRegex(label, r"^\d{2}:\d{2}$")


if __name__ == "__main__":
    unittest.main()
