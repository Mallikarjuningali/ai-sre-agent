"""
Tests for collector/alb.py::get_metric() (issue #9, part 1).

Before this fix, ANY exception from the CloudWatch call (throttling,
denied permissions, a transient network error) was caught and silently
turned into a literal 0 - identical to a genuinely successful call that
found no datapoints. For ELB-level error-count metrics in particular
(HTTPCode_ELB_4XX/5XX_Count, consumed via get_elb_4xx()/get_elb_5xx()),
that meant a failed collection run could report "zero errors" instead
of "unknown" - exactly the data fabrication the issue is about.

Fix: the exception path now returns None, while the genuinely-empty-
response path still returns 0 - the two cases must stay distinguishable.
"""
import unittest
from datetime import datetime
from unittest.mock import MagicMock

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path + datetime.UTC shim

import collector.alb as alb_mod


class TestGetMetricFailureVsEmpty(unittest.TestCase):

    def setUp(self):
        self._orig_cloudwatch = alb_mod.cloudwatch
        alb_mod.cloudwatch = MagicMock()

    def tearDown(self):
        alb_mod.cloudwatch = self._orig_cloudwatch

    def test_exception_returns_none_not_zero(self):
        alb_mod.cloudwatch.get_metric_statistics.side_effect = Exception("Throttling")

        result = alb_mod.get_metric("AWS/ApplicationELB", "HTTPCode_ELB_5XX_Count", [{"Name": "LoadBalancer", "Value": "app/x"}])

        self.assertIsNone(result)

    def test_empty_datapoints_still_returns_zero(self):
        alb_mod.cloudwatch.get_metric_statistics.return_value = {"Datapoints": []}

        result = alb_mod.get_metric("AWS/ApplicationELB", "HTTPCode_ELB_5XX_Count", [{"Name": "LoadBalancer", "Value": "app/x"}])

        self.assertEqual(result, 0)

    def test_success_returns_latest_datapoint_rounded(self):
        alb_mod.cloudwatch.get_metric_statistics.return_value = {
            "Datapoints": [
                {"Timestamp": datetime(2026, 1, 1, 10, 0), "Sum": 3.111},
                {"Timestamp": datetime(2026, 1, 1, 10, 5), "Sum": 7.777},
            ]
        }

        result = alb_mod.get_metric("AWS/ApplicationELB", "HTTPCode_ELB_5XX_Count", [{"Name": "LoadBalancer", "Value": "app/x"}])

        self.assertEqual(result, 7.78)


if __name__ == "__main__":
    unittest.main()
