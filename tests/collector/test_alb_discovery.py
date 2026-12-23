"""
Tests for collector/alb.py's AWS discovery functions (issue #12 - zero
prior coverage for discover_load_balancers/discover_target_groups/
discover_target_health/get_alb_dimension). No real AWS calls - the
module-level elbv2 client is mocked.
"""
import unittest
from unittest.mock import MagicMock

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

import collector.alb as alb_mod


class TestDiscoverLoadBalancers(unittest.TestCase):

    def setUp(self):
        self._orig_elbv2 = alb_mod.elbv2
        alb_mod.elbv2 = MagicMock()

    def tearDown(self):
        alb_mod.elbv2 = self._orig_elbv2

    def test_filters_out_non_application_load_balancers(self):
        alb_mod.elbv2.get_paginator.return_value.paginate.return_value = [
            {"LoadBalancers": [
                {"LoadBalancerName": "app-1", "Type": "application"},
                {"LoadBalancerName": "net-1", "Type": "network"},
            ]}
        ]

        result = alb_mod.discover_load_balancers()

        self.assertEqual([lb["LoadBalancerName"] for lb in result], ["app-1"])

    def test_aggregates_across_pages(self):
        alb_mod.elbv2.get_paginator.return_value.paginate.return_value = [
            {"LoadBalancers": [{"LoadBalancerName": "app-1", "Type": "application"}]},
            {"LoadBalancers": [{"LoadBalancerName": "app-2", "Type": "application"}]},
        ]

        result = alb_mod.discover_load_balancers()

        self.assertEqual(len(result), 2)

    def test_no_load_balancers_returns_empty_list(self):
        alb_mod.elbv2.get_paginator.return_value.paginate.return_value = [
            {"LoadBalancers": []}
        ]

        result = alb_mod.discover_load_balancers()

        self.assertEqual(result, [])


class TestDiscoverTargetGroups(unittest.TestCase):

    def setUp(self):
        self._orig_elbv2 = alb_mod.elbv2
        alb_mod.elbv2 = MagicMock()

    def tearDown(self):
        alb_mod.elbv2 = self._orig_elbv2

    def test_returns_target_groups_for_given_lb_arn(self):
        alb_mod.elbv2.describe_target_groups.return_value = {
            "TargetGroups": [{"TargetGroupName": "tg-1"}]
        }

        result = alb_mod.discover_target_groups("arn:aws:elasticloadbalancing:...:loadbalancer/app/x/abc")

        self.assertEqual(result, [{"TargetGroupName": "tg-1"}])
        alb_mod.elbv2.describe_target_groups.assert_called_once_with(
            LoadBalancerArn="arn:aws:elasticloadbalancing:...:loadbalancer/app/x/abc"
        )


class TestDiscoverTargetHealth(unittest.TestCase):

    def setUp(self):
        self._orig_elbv2 = alb_mod.elbv2
        alb_mod.elbv2 = MagicMock()

    def tearDown(self):
        alb_mod.elbv2 = self._orig_elbv2

    def test_shapes_target_health_descriptions(self):
        alb_mod.elbv2.describe_target_health.return_value = {
            "TargetHealthDescriptions": [
                {
                    "Target": {"Id": "i-1", "Port": 80},
                    "TargetHealth": {"State": "unhealthy", "Reason": "Target.Timeout", "Description": "did not respond"},
                }
            ]
        }

        result = alb_mod.discover_target_health("arn:aws:elasticloadbalancing:...:targetgroup/tg-1/abc")

        self.assertEqual(result, [{
            "instance_id": "i-1",
            "port": 80,
            "health": "unhealthy",
            "reason": "Target.Timeout",
            "description": "did not respond",
        }])

    def test_missing_reason_and_description_default_to_empty_string(self):
        alb_mod.elbv2.describe_target_health.return_value = {
            "TargetHealthDescriptions": [
                {"Target": {"Id": "i-1", "Port": 80}, "TargetHealth": {"State": "healthy"}},
            ]
        }

        result = alb_mod.discover_target_health("arn:...")

        self.assertEqual(result[0]["reason"], "")
        self.assertEqual(result[0]["description"], "")

    def test_no_targets_returns_empty_list(self):
        alb_mod.elbv2.describe_target_health.return_value = {"TargetHealthDescriptions": []}

        result = alb_mod.discover_target_health("arn:...")

        self.assertEqual(result, [])


class TestGetAlbDimension(unittest.TestCase):

    def test_extracts_dimension_after_loadbalancer_segment(self):
        arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/prod-alb/50dc6c495c0c9188"

        self.assertEqual(alb_mod.get_alb_dimension(arn), "app/prod-alb/50dc6c495c0c9188")

    def test_malformed_arn_returns_none_not_raise(self):
        self.assertIsNone(alb_mod.get_alb_dimension("not-a-real-arn"))


if __name__ == "__main__":
    unittest.main()
