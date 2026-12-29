"""
Tests for issue #10 (part 1): single-resource investigations used to
re-collect the ENTIRE fleet - cloudwatch.py/alb.py/autoscaling.py always
fetched every metric for every EC2 instance/ALB/ASG in the account, even
though api/investigation_manager.py::_execute_resource() was only ever
going to analyze one of them.

Fix: each collector's main() now accepts an optional resource_id. When
given, every resource OTHER than the target gets an identity-only
skeleton entry (no CloudWatch calls) instead of its usual full metric
fetch - the target resource is completely unaffected, and still gets
every metric it always did. resource_id=None (the default, used by the
full/fleet-wide investigation) collects everyone in full, unchanged.
"""
import unittest
from unittest.mock import MagicMock, patch

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path + datetime.UTC shim

import collector.alb as alb_mod
import collector.autoscaling as asg_mod
import collector.cloudwatch as cw_mod


def _instance(instance_id):
    return {
        "InstanceId": instance_id,
        "Name": "web",
        "State": "running",
        "PrivateIP": "10.0.0.1",
        "PublicIP": "1.2.3.4",
    }


class TestCloudwatchResourceScoping(unittest.TestCase):

    def test_only_target_instance_gets_full_metrics(self):
        with patch.object(cw_mod, "get_instances", return_value=[_instance("i-1"), _instance("i-2")]), \
             patch.object(cw_mod, "get_cloudwatch_alarms", return_value=[]), \
             patch.object(cw_mod, "collect_instance_metrics") as mock_collect:

            mock_collect.return_value = {"InstanceId": "i-1", "CPU": 42}

            data = cw_mod.collect_cloudwatch_data(MagicMock(), resource_id="i-1")

        mock_collect.assert_called_once()
        self.assertEqual(mock_collect.call_args[0][0]["InstanceId"], "i-1")

        by_id = {i["InstanceId"]: i for i in data["Instances"]}
        self.assertEqual(by_id["i-1"], {"InstanceId": "i-1", "CPU": 42})
        self.assertIsNone(by_id["i-2"]["CPU"])
        self.assertEqual(by_id["i-2"]["MetricTrends"], {})

    def test_no_resource_id_collects_everyone_in_full(self):
        """resource_id=None (the default - full/fleet-wide investigation)
        must be unaffected by this change."""
        with patch.object(cw_mod, "get_instances", return_value=[_instance("i-1"), _instance("i-2")]), \
             patch.object(cw_mod, "get_cloudwatch_alarms", return_value=[]), \
             patch.object(cw_mod, "collect_instance_metrics") as mock_collect:

            mock_collect.side_effect = lambda instance, alarm_lookup, **kwargs: {"InstanceId": instance["InstanceId"]}

            cw_mod.collect_cloudwatch_data(MagicMock())

        self.assertEqual(mock_collect.call_count, 2)


class TestAlbResourceScoping(unittest.TestCase):

    def _alb(self, name):
        return {
            "LoadBalancerName": name,
            "DNSName": f"{name}.example.com",
            "Scheme": "internet-facing",
            "State": {"Code": "active"},
            "VpcId": "vpc-1",
            "LoadBalancerArn": f"arn:aws:elasticloadbalancing:x:y:loadbalancer/app/{name}/abc",
        }

    def test_only_target_alb_fetches_metrics(self):
        with patch.object(alb_mod, "discover_load_balancers", return_value=[self._alb("alb-1"), self._alb("alb-2")]), \
             patch.object(alb_mod, "write_json") as mock_write, \
             patch.object(alb_mod, "get_request_count_stats", return_value=(10, None)) as mock_rc, \
             patch.object(alb_mod, "get_target_response_time_stats", return_value=(0.1, None)), \
             patch.object(alb_mod, "get_elb_4xx", return_value=0), \
             patch.object(alb_mod, "get_elb_5xx", return_value=0), \
             patch.object(alb_mod, "get_target_4xx_stats", return_value=(0, None)), \
             patch.object(alb_mod, "get_target_5xx_stats", return_value=(0, None)), \
             patch.object(alb_mod, "discover_target_groups", return_value=[]):

            alb_mod.main(alarm_lookup=MagicMock(), resource_id="alb-1")

        mock_rc.assert_called_once()

        payload = mock_write.call_args[0][1]
        by_name = {r["alb_name"]: r for r in payload["resources"]}

        self.assertEqual(by_name["alb-1"]["metrics"]["request_count"], 10)
        self.assertIsNone(by_name["alb-2"]["metrics"]["request_count"])
        self.assertEqual(by_name["alb-2"]["target_groups"], [])


class TestAutoscalingResourceScoping(unittest.TestCase):

    def _asg(self, name):
        return {
            "AutoScalingGroupName": name,
            "MinSize": 1,
            "MaxSize": 3,
            "DesiredCapacity": 2,
            "DefaultCooldown": 300,
            "HealthCheckType": "EC2",
            "HealthCheckGracePeriod": 300,
            "AvailabilityZones": ["us-east-1a"],
            "TargetGroupARNs": [],
            "Instances": [],
        }

    def test_only_target_asg_fetches_metrics(self):
        with patch.object(asg_mod, "discover_auto_scaling_groups", return_value=[self._asg("asg-1"), self._asg("asg-2")]), \
             patch.object(asg_mod, "write_json") as mock_write, \
             patch.object(asg_mod, "get_desired_capacity_stats", return_value=(2, None)) as mock_desired, \
             patch.object(asg_mod, "get_inservice_instances_stats", return_value=(2, None)), \
             patch.object(asg_mod, "get_pending_instances_stats", return_value=(0, None)), \
             patch.object(asg_mod, "discover_scaling_policies", return_value=[]), \
             patch.object(asg_mod, "discover_scaling_activities", return_value=[]):

            asg_mod.main(alarm_lookup=MagicMock(), resource_id="asg-1")

        mock_desired.assert_called_once()

        payload = mock_write.call_args[0][1]
        by_name = {r["asg_name"]: r for r in payload["resources"]}

        self.assertEqual(by_name["asg-1"]["metrics"]["desired_capacity"], 2)
        self.assertIsNone(by_name["asg-2"]["metrics"]["desired_capacity"])
        self.assertEqual(by_name["asg-2"]["scaling_policies"], [])


if __name__ == "__main__":
    unittest.main()
