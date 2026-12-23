"""
Tests for api/resource_discovery.py (issue #12 - zero prior coverage).
No real AWS calls - get_instances()/discover_load_balancers()/
discover_auto_scaling_groups() are mocked at the point resource_discovery.py
imported them.
"""
import unittest
from unittest.mock import patch

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

import api.resource_discovery as rd_mod
from api.resource_discovery import discover_resources


class TestDiscoverResources(unittest.TestCase):

    def setUp(self):
        self.instances_patch = patch.object(rd_mod, "get_instances")
        self.albs_patch = patch.object(rd_mod, "discover_load_balancers")
        self.asgs_patch = patch.object(rd_mod, "discover_auto_scaling_groups")
        self.mock_instances = self.instances_patch.start()
        self.mock_albs = self.albs_patch.start()
        self.mock_asgs = self.asgs_patch.start()
        self.addCleanup(self.instances_patch.stop)
        self.addCleanup(self.albs_patch.stop)
        self.addCleanup(self.asgs_patch.stop)
        self.mock_instances.return_value = []
        self.mock_albs.return_value = []
        self.mock_asgs.return_value = []

    def test_shape_has_all_three_resource_types_even_when_empty(self):
        result = discover_resources()

        self.assertEqual(result, {
            "EC2 Instance": [],
            "Load Balancer": [],
            "Auto Scaling Group": [],
        })

    def test_ec2_instance_uses_name_tag_as_label(self):
        self.mock_instances.return_value = [
            {"InstanceId": "i-1", "Name": "web-server"},
        ]

        result = discover_resources()

        self.assertEqual(result["EC2 Instance"], [{"id": "i-1", "label": "web-server"}])

    def test_ec2_instance_falls_back_to_id_when_no_name(self):
        self.mock_instances.return_value = [{"InstanceId": "i-1"}]

        result = discover_resources()

        self.assertEqual(result["EC2 Instance"], [{"id": "i-1", "label": "i-1"}])

    def test_instance_with_no_id_is_skipped(self):
        self.mock_instances.return_value = [{"Name": "orphan"}]

        result = discover_resources()

        self.assertEqual(result["EC2 Instance"], [])

    def test_alb_id_and_label_are_both_the_name(self):
        self.mock_albs.return_value = [{"LoadBalancerName": "app/my-alb/abc123"}]

        result = discover_resources()

        self.assertEqual(result["Load Balancer"], [{"id": "app/my-alb/abc123", "label": "app/my-alb/abc123"}])

    def test_alb_with_no_name_is_skipped(self):
        self.mock_albs.return_value = [{"LoadBalancerArn": "arn:..."}]

        result = discover_resources()

        self.assertEqual(result["Load Balancer"], [])

    def test_asg_id_and_label_are_both_the_name(self):
        self.mock_asgs.return_value = [{"AutoScalingGroupName": "my-asg"}]

        result = discover_resources()

        self.assertEqual(result["Auto Scaling Group"], [{"id": "my-asg", "label": "my-asg"}])

    def test_each_resource_type_sorted_by_id(self):
        self.mock_instances.return_value = [
            {"InstanceId": "i-zebra"},
            {"InstanceId": "i-apple"},
        ]

        result = discover_resources()

        self.assertEqual([r["id"] for r in result["EC2 Instance"]], ["i-apple", "i-zebra"])

    def test_underlying_exception_propagates_not_swallowed(self):
        self.mock_instances.side_effect = Exception("AWS throttled")

        with self.assertRaises(Exception):
            discover_resources()


if __name__ == "__main__":
    unittest.main()
