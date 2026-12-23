"""
Tests for utils/metric_stats.py's fetch_metric_datapoints()/
fetch_metric_stats() and the three collectors' thin wrappers around them
(issue #14).

collector/cloudwatch.py, collector/alb.py and collector/autoscaling.py
each used to carry their own copy of this exact fetch logic, and had
already drifted: cloudwatch.py's own copy caught and discarded the
CloudWatch exception with NO logging at all, unlike alb.py's/
autoscaling.py's (which both logged it) - a failed CloudWatch call for
an EC2 instance's trend data used to fail completely silently. These
tests cover the shared implementation directly, then confirm each
collector's wrapper still behaves the same from the outside (same
signature, same return shape) and that cloudwatch.py's silent-failure
gap is now closed.
"""
import unittest
from datetime import datetime
from unittest.mock import MagicMock

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path + datetime.UTC shim

from utils.metric_stats import fetch_metric_datapoints, fetch_metric_stats

import collector.cloudwatch as cloudwatch_mod
import collector.alb as alb_mod
import collector.autoscaling as autoscaling_mod


class TestFetchMetricDatapoints(unittest.TestCase):

    def test_exception_logs_and_returns_empty_list(self):
        client = MagicMock()
        client.get_metric_statistics.side_effect = Exception("Throttling")
        logger = MagicMock()

        result = fetch_metric_datapoints(
            client, "AWS/EC2", "CPUUtilization", [{"Name": "InstanceId", "Value": "i-1"}],
            "Average", lookback_minutes=60, period_seconds=300, logger=logger,
        )

        self.assertEqual(result, [])
        logger.error.assert_called_once()

    def test_exception_without_logger_does_not_raise(self):
        client = MagicMock()
        client.get_metric_statistics.side_effect = Exception("Throttling")

        result = fetch_metric_datapoints(
            client, "AWS/EC2", "CPUUtilization", [{"Name": "InstanceId", "Value": "i-1"}],
            "Average", lookback_minutes=60, period_seconds=300, logger=None,
        )

        self.assertEqual(result, [])

    def test_success_returns_formatted_datapoints(self):
        client = MagicMock()
        client.get_metric_statistics.return_value = {
            "Datapoints": [{"Timestamp": datetime(2026, 1, 1, 10, 0), "Average": 42.0}]
        }

        result = fetch_metric_datapoints(
            client, "AWS/EC2", "CPUUtilization", [{"Name": "InstanceId", "Value": "i-1"}],
            "Average", lookback_minutes=60, period_seconds=300, logger=None,
        )

        self.assertEqual(result, [{"timestamp": datetime(2026, 1, 1, 10, 0), "value": 42.0}])


class TestFetchMetricStats(unittest.TestCase):

    def test_empty_datapoints_returns_none_none(self):
        client = MagicMock()
        client.get_metric_statistics.return_value = {"Datapoints": []}
        alarm_lookup = MagicMock()

        latest, payload = fetch_metric_stats(
            client, "AWS/EC2", "CPUUtilization", [{"Name": "InstanceId", "Value": "i-1"}],
            alarm_lookup, "Average", "%", lookback_minutes=60, period_seconds=300,
        )

        self.assertIsNone(latest)
        self.assertIsNone(payload)

    def test_success_rounds_latest_and_queries_threshold(self):
        client = MagicMock()
        client.get_metric_statistics.return_value = {
            "Datapoints": [
                {"Timestamp": datetime(2026, 1, 1, 10, 0), "Average": 10.111},
                {"Timestamp": datetime(2026, 1, 1, 10, 5), "Average": 20.999},
            ]
        }
        alarm_lookup = MagicMock()
        alarm_lookup.find_threshold.return_value = {"V": 80, "OP": "GT"}

        latest, payload = fetch_metric_stats(
            client, "AWS/EC2", "CPUUtilization", [{"Name": "InstanceId", "Value": "i-1"}],
            alarm_lookup, "Average", "%", lookback_minutes=60, period_seconds=300,
        )

        self.assertEqual(latest, 21.0)
        self.assertEqual(payload["TH"], {"V": 80, "OP": "GT"})
        alarm_lookup.find_threshold.assert_called_once_with(
            "AWS/EC2", "CPUUtilization", [{"Name": "InstanceId", "Value": "i-1"}]
        )


class TestCloudwatchWrapperNowLogs(unittest.TestCase):
    """cloudwatch.py's own pre-fix copy swallowed this exception with no
    logging at all - the one genuine behavioral fix bundled into this
    consolidation."""

    def setUp(self):
        self._orig_cloudwatch = cloudwatch_mod.cloudwatch
        self._orig_logger = cloudwatch_mod.logger
        cloudwatch_mod.cloudwatch = MagicMock()
        cloudwatch_mod.logger = MagicMock()

    def tearDown(self):
        cloudwatch_mod.cloudwatch = self._orig_cloudwatch
        cloudwatch_mod.logger = self._orig_logger

    def test_get_metric_datapoints_exception_is_now_logged(self):
        cloudwatch_mod.cloudwatch.get_metric_statistics.side_effect = Exception("Denied")

        result = cloudwatch_mod.get_metric_datapoints(
            "AWS/EC2", "CPUUtilization", [{"Name": "InstanceId", "Value": "i-1"}]
        )

        self.assertEqual(result, [])
        cloudwatch_mod.logger.error.assert_called_once()

    def test_get_metric_stats_success(self):
        cloudwatch_mod.cloudwatch.get_metric_statistics.return_value = {
            "Datapoints": [{"Timestamp": datetime(2026, 1, 1, 10, 0), "Average": 55.4}]
        }
        alarm_lookup = MagicMock()
        alarm_lookup.find_threshold.return_value = None

        latest, payload = cloudwatch_mod.get_metric_stats(
            "AWS/EC2", "CPUUtilization", [{"Name": "InstanceId", "Value": "i-1"}], alarm_lookup
        )

        self.assertEqual(latest, 55.4)
        self.assertNotIn("TH", payload)


class TestAlbWrapperStillWorks(unittest.TestCase):

    def setUp(self):
        self._orig_cloudwatch = alb_mod.cloudwatch
        alb_mod.cloudwatch = MagicMock()

    def tearDown(self):
        alb_mod.cloudwatch = self._orig_cloudwatch

    def test_get_metric_stats_success(self):
        alb_mod.cloudwatch.get_metric_statistics.return_value = {
            "Datapoints": [{"Timestamp": datetime(2026, 1, 1, 10, 0), "Sum": 3.0}]
        }
        alarm_lookup = MagicMock()
        alarm_lookup.find_threshold.return_value = None

        latest, payload = alb_mod.get_metric_stats(
            "AWS/ApplicationELB", "RequestCount", [{"Name": "LoadBalancer", "Value": "app/x"}], alarm_lookup
        )

        self.assertEqual(latest, 3.0)
        self.assertIsNotNone(payload)


class TestAutoscalingWrapperStillWorks(unittest.TestCase):

    def setUp(self):
        self._orig_cloudwatch = autoscaling_mod.cloudwatch
        autoscaling_mod.cloudwatch = MagicMock()

    def tearDown(self):
        autoscaling_mod.cloudwatch = self._orig_cloudwatch

    def test_get_metric_stats_success_uses_asg_namespace_and_dimensions(self):
        autoscaling_mod.cloudwatch.get_metric_statistics.return_value = {
            "Datapoints": [{"Timestamp": datetime(2026, 1, 1, 10, 0), "Average": 2.0}]
        }
        alarm_lookup = MagicMock()
        alarm_lookup.find_threshold.return_value = None

        latest, payload = autoscaling_mod.get_metric_stats("GroupDesiredCapacity", "my-asg", alarm_lookup)

        self.assertEqual(latest, 2.0)
        self.assertIsNotNone(payload)

        call_kwargs = autoscaling_mod.cloudwatch.get_metric_statistics.call_args.kwargs
        self.assertEqual(call_kwargs["Namespace"], autoscaling_mod.ASG_NAMESPACE)
        self.assertEqual(
            call_kwargs["Dimensions"], autoscaling_mod.asg_dimensions("my-asg")
        )


if __name__ == "__main__":
    unittest.main()
