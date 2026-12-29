"""
Tests for utils/time_window.py - the new shared (start, end) concept
backing the Single Resource Investigation custom time-window feature.
Pure logic, no AWS calls.
"""
import unittest
from datetime import datetime, timedelta, UTC

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

from utils.time_window import (
    InvalidTimeWindowError,
    MAX_DATAPOINTS_PER_CALL,
    TimeWindow,
    select_period_seconds,
    validate_cloudtrail_age,
    validate_cloudwatch_age,
)


class TestTimeWindowConstruction(unittest.TestCase):

    def test_valid_window_constructs(self):
        end = datetime.now(UTC)
        start = end - timedelta(hours=1)
        window = TimeWindow(start, end)
        self.assertEqual(window.start, start)
        self.assertEqual(window.end, end)

    def test_naive_datetime_rejected(self):
        end = datetime.now(UTC)
        start_naive = datetime.now()  # no tzinfo
        with self.assertRaises(InvalidTimeWindowError):
            TimeWindow(start_naive, end)

    def test_end_before_start_rejected(self):
        now = datetime.now(UTC)
        with self.assertRaises(InvalidTimeWindowError):
            TimeWindow(start=now, end=now - timedelta(hours=1))

    def test_end_equal_start_rejected(self):
        now = datetime.now(UTC)
        with self.assertRaises(InvalidTimeWindowError):
            TimeWindow(start=now, end=now)

    def test_start_in_future_rejected(self):
        now = datetime.now(UTC)
        with self.assertRaises(InvalidTimeWindowError):
            TimeWindow(start=now + timedelta(hours=1), end=now + timedelta(hours=2))

    def test_end_in_future_is_clamped_to_now(self):
        now = datetime.now(UTC)
        window = TimeWindow(start=now - timedelta(hours=1), end=now + timedelta(days=1))
        self.assertLessEqual(window.end, datetime.now(UTC))

    def test_non_utc_timezone_normalized_to_utc(self):
        from zoneinfo import ZoneInfo
        ist = ZoneInfo("Asia/Kolkata")
        end = datetime.now(UTC)
        start = (end - timedelta(hours=1)).astimezone(ist)
        window = TimeWindow(start, end)
        self.assertEqual(window.start.tzinfo, UTC)

    def test_duration_seconds(self):
        end = datetime.now(UTC)
        window = TimeWindow(end - timedelta(hours=2), end)
        self.assertAlmostEqual(window.duration_seconds, 7200, delta=1)


class TestTimeWindowDefault(unittest.TestCase):

    def test_default_matches_lookback_minutes(self):
        window = TimeWindow.default(lookback_minutes=60)
        self.assertAlmostEqual(window.duration_seconds, 3600, delta=2)

    def test_default_with_explicit_end(self):
        end = datetime(2026, 1, 1, tzinfo=UTC)
        window = TimeWindow.default(lookback_minutes=10, end=end)
        self.assertEqual(window.end, end)
        self.assertEqual(window.start, end - timedelta(minutes=10))


class TestValidateAge(unittest.TestCase):

    def test_cloudwatch_age_within_limit_passes(self):
        window = TimeWindow.default(lookback_minutes=60)
        validate_cloudwatch_age(window)  # must not raise

    def test_cloudwatch_age_beyond_limit_raises(self):
        now = datetime.now(UTC)
        window = TimeWindow(start=now - timedelta(days=500), end=now - timedelta(days=499))
        with self.assertRaises(InvalidTimeWindowError):
            validate_cloudwatch_age(window)

    def test_cloudtrail_age_within_limit_passes(self):
        window = TimeWindow.default(lookback_minutes=60)
        validate_cloudtrail_age(window)  # must not raise

    def test_cloudtrail_age_beyond_limit_raises(self):
        now = datetime.now(UTC)
        window = TimeWindow(start=now - timedelta(days=100), end=now - timedelta(days=99))
        with self.assertRaises(InvalidTimeWindowError):
            validate_cloudtrail_age(window)


class TestSelectPeriodSeconds(unittest.TestCase):

    def test_one_hour_window_gets_five_minute_period(self):
        window = TimeWindow.default(lookback_minutes=60)
        self.assertEqual(select_period_seconds(window), 300)

    def test_three_hour_window_gets_fifteen_minute_period(self):
        window = TimeWindow.default(lookback_minutes=3 * 60)
        self.assertEqual(select_period_seconds(window), 900)

    def test_six_hour_window_gets_thirty_minute_period(self):
        window = TimeWindow.default(lookback_minutes=6 * 60)
        self.assertEqual(select_period_seconds(window), 1800)

    def test_five_hour_window_does_not_come_back_as_one_minute_points(self):
        """The user's own reported case: a 5-6 hour custom window must
        not come back as hundreds of 1-minute datapoints - readability,
        not just the datapoint cap, drives the period for a window this
        wide (see _span_readability_period's docstring)."""
        window = TimeWindow.default(lookback_minutes=5 * 60)
        period = select_period_seconds(window)
        self.assertEqual(period, 1800)
        self.assertLessEqual(window.duration_seconds / period, 10 + 1)  # ~10 points, not ~300

    def test_twelve_hour_window_gets_hourly_period(self):
        window = TimeWindow.default(lookback_minutes=12 * 60)
        self.assertEqual(select_period_seconds(window), 3600)

    def test_one_day_window_gets_hourly_period(self):
        window = TimeWindow.default(lookback_minutes=24 * 60)
        self.assertEqual(select_period_seconds(window), 3600)

    def test_three_day_window_gets_three_hourly_period(self):
        window = TimeWindow.default(lookback_minutes=3 * 24 * 60)
        self.assertEqual(select_period_seconds(window), 10800)

    def test_seven_day_window_gets_three_hourly_period(self):
        window = TimeWindow.default(lookback_minutes=7 * 24 * 60)
        self.assertEqual(select_period_seconds(window), 10800)

    def test_twenty_day_window_gets_daily_period(self):
        window = TimeWindow.default(lookback_minutes=20 * 24 * 60)
        self.assertEqual(select_period_seconds(window), 86400)

    def test_thirty_day_window_gets_daily_period(self):
        window = TimeWindow.default(lookback_minutes=30 * 24 * 60)
        self.assertEqual(select_period_seconds(window), 86400)

    def test_ninety_day_window_gets_daily_period(self):
        window = TimeWindow.default(lookback_minutes=90 * 24 * 60)
        self.assertEqual(select_period_seconds(window), 86400)

    def test_beyond_ninety_days_gets_three_day_period(self):
        now = datetime.now(UTC)
        window = TimeWindow(start=now - timedelta(days=120), end=now)
        self.assertEqual(select_period_seconds(window), 259200)

    def test_period_scales_up_to_respect_datapoint_cap(self):
        now = datetime.now(UTC)
        window = TimeWindow(start=now - timedelta(days=10), end=now)
        period = select_period_seconds(window)
        self.assertLessEqual(window.duration_seconds / period, MAX_DATAPOINTS_PER_CALL)

    def test_old_window_never_requests_finer_than_retained_resolution(self):
        now = datetime.now(UTC)
        # 20 days back - 1-minute resolution (15-day retention) must not
        # be selected even if the window were short enough to allow it.
        window = TimeWindow(start=now - timedelta(days=20), end=now - timedelta(days=19, hours=23))
        period = select_period_seconds(window)
        self.assertGreaterEqual(period, 300)

    def test_very_wide_old_window_falls_back_to_coarsest_valid_period(self):
        now = datetime.now(UTC)
        window = TimeWindow(start=now - timedelta(days=450), end=now)
        period = select_period_seconds(window)
        self.assertLessEqual(window.duration_seconds / period, MAX_DATAPOINTS_PER_CALL)


if __name__ == "__main__":
    unittest.main()
