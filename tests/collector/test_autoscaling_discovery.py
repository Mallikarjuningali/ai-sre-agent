"""
Tests for collector/autoscaling.py's AWS discovery functions (issue
#12 - zero prior coverage for discover_auto_scaling_groups/
discover_scaling_activities/discover_scaling_policies/asg_dimensions).
No real AWS calls - the module-level autoscaling client is mocked.
"""
import unittest
from unittest.mock import MagicMock

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

from botocore.exceptions import ClientError

import collector.autoscaling as autoscaling_mod


class TestDiscoverAutoScalingGroups(unittest.TestCase):

    def setUp(self):
        self._orig_client = autoscaling_mod.autoscaling
        autoscaling_mod.autoscaling = MagicMock()

    def tearDown(self):
        autoscaling_mod.autoscaling = self._orig_client

    def test_aggregates_across_pages(self):
        autoscaling_mod.autoscaling.get_paginator.return_value.paginate.return_value = [
            {"AutoScalingGroups": [{"AutoScalingGroupName": "asg-1"}]},
            {"AutoScalingGroups": [{"AutoScalingGroupName": "asg-2"}]},
        ]

        result = autoscaling_mod.discover_auto_scaling_groups()

        self.assertEqual(len(result), 2)

    def test_no_groups_returns_empty_list(self):
        autoscaling_mod.autoscaling.get_paginator.return_value.paginate.return_value = [
            {"AutoScalingGroups": []}
        ]

        result = autoscaling_mod.discover_auto_scaling_groups()

        self.assertEqual(result, [])

    def test_aws_client_error_is_reraised_not_swallowed_to_empty(self):
        """A failed discovery call must never be mistaken for 'account
        genuinely has 0 ASGs' - that would make main() skip writing
        autoscaling.json for this run entirely."""
        autoscaling_mod.autoscaling.get_paginator.side_effect = ClientError(
            {"Error": {"Code": "Throttling", "Message": "Rate exceeded"}}, "DescribeAutoScalingGroups"
        )

        with self.assertRaises(ClientError):
            autoscaling_mod.discover_auto_scaling_groups()


class TestDiscoverScalingActivities(unittest.TestCase):

    def setUp(self):
        self._orig_client = autoscaling_mod.autoscaling
        autoscaling_mod.autoscaling = MagicMock()

    def tearDown(self):
        autoscaling_mod.autoscaling = self._orig_client

    def test_returns_activities_for_given_asg(self):
        autoscaling_mod.autoscaling.describe_scaling_activities.return_value = {
            "Activities": [{"StatusCode": "Successful"}]
        }

        result = autoscaling_mod.discover_scaling_activities("my-asg")

        self.assertEqual(result, [{"StatusCode": "Successful"}])
        autoscaling_mod.autoscaling.describe_scaling_activities.assert_called_once_with(
            AutoScalingGroupName="my-asg", MaxRecords=10
        )

    def test_exception_returns_empty_list_not_raise(self):
        autoscaling_mod.autoscaling.describe_scaling_activities.side_effect = Exception("boom")

        result = autoscaling_mod.discover_scaling_activities("my-asg")

        self.assertEqual(result, [])


class TestDiscoverScalingPolicies(unittest.TestCase):

    def setUp(self):
        self._orig_client = autoscaling_mod.autoscaling
        autoscaling_mod.autoscaling = MagicMock()

    def tearDown(self):
        autoscaling_mod.autoscaling = self._orig_client

    def test_returns_policies_for_given_asg(self):
        autoscaling_mod.autoscaling.describe_policies.return_value = {
            "ScalingPolicies": [{"PolicyName": "scale-up"}]
        }

        result = autoscaling_mod.discover_scaling_policies("my-asg")

        self.assertEqual(result, [{"PolicyName": "scale-up"}])

    def test_exception_returns_empty_list_not_raise(self):
        autoscaling_mod.autoscaling.describe_policies.side_effect = Exception("boom")

        result = autoscaling_mod.discover_scaling_policies("my-asg")

        self.assertEqual(result, [])


class TestAsgDimensions(unittest.TestCase):

    def test_builds_expected_dimension_shape(self):
        self.assertEqual(
            autoscaling_mod.asg_dimensions("my-asg"),
            [{"Name": "AutoScalingGroupName", "Value": "my-asg"}],
        )


if __name__ == "__main__":
    unittest.main()
