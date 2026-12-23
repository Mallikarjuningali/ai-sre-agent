"""
Tests for llm/sanitizer.py (issue #12 - this module had zero test
coverage). Purely in-memory, no AWS/Gemini calls - sanitize() is a pure
function over a plain dict.
"""
import unittest

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

from llm.sanitizer import Sanitizer


class TestSanitizeCloudwatch(unittest.TestCase):

    def setUp(self):
        self.sanitizer = Sanitizer()

    def test_drops_metrics_with_no_trend_summary(self):
        context = {
            "resource_type": "EC2 Instance",
            "context": {
                "cloudwatch": {
                    "State": "running",
                    "MetricTrends": {"CPU": {"latest": 50, "average": 40}},
                }
            },
        }

        result = self.sanitizer.sanitize(context)

        self.assertEqual(result["context"]["cloudwatch"], {
            "state": "running",
            "cpu": {"latest": 50, "average": 40},
        })

    def test_missing_cloudwatch_key_passes_through(self):
        context = {"resource_type": "EC2 Instance", "context": {}}

        result = self.sanitizer.sanitize(context)

        self.assertNotIn("cloudwatch", result["context"])

    def test_does_not_mutate_input(self):
        context = {
            "resource_type": "EC2 Instance",
            "context": {"cloudwatch": {"State": "running", "MetricTrends": {}}},
        }

        self.sanitizer.sanitize(context)

        self.assertEqual(context["context"]["cloudwatch"]["State"], "running")


class TestSanitizeAlb(unittest.TestCase):

    def setUp(self):
        self.sanitizer = Sanitizer()

    def test_strips_to_health_reason_description_only(self):
        context = {
            "resource_type": "EC2 Instance",
            "context": {
                "alb": {
                    "health": "unhealthy",
                    "reason": "Target.Timeout",
                    "description": "did not respond",
                    "target_group_arn": "arn:aws:elasticloadbalancing:...",
                }
            },
        }

        result = self.sanitizer.sanitize(context)

        self.assertEqual(result["context"]["alb"], {
            "target_health": "unhealthy",
            "failure_reason": "Target.Timeout",
            "failure_description": "did not respond",
        })
        self.assertNotIn("target_group_arn", result["context"]["alb"])


class TestSanitizeAutoscaling(unittest.TestCase):

    def setUp(self):
        self.sanitizer = Sanitizer()

    def test_strips_to_three_fields(self):
        context = {
            "resource_type": "EC2 Instance",
            "context": {
                "autoscaling": {
                    "health_status": "Healthy",
                    "lifecycle_state": "InService",
                    "instance_type": "t3.micro",
                    "availability_zone": "us-east-1a",
                }
            },
        }

        result = self.sanitizer.sanitize(context)

        self.assertEqual(result["context"]["autoscaling"], {
            "health_status": "Healthy",
            "lifecycle_state": "InService",
            "instance_type": "t3.micro",
        })


class TestSanitizeCloudtrail(unittest.TestCase):

    def setUp(self):
        self.sanitizer = Sanitizer()

    def test_deduplicates_by_event_name_keeping_first(self):
        context = {
            "resource_type": "EC2 Instance",
            "context": {
                "cloudtrail": [
                    {"event_name": "StopInstances", "service": "ec2.amazonaws.com", "error_code": None, "user": "alice"},
                    {"event_name": "StopInstances", "service": "ec2.amazonaws.com", "error_code": None, "user": "bob"},
                    {"event_name": "StartInstances", "service": "ec2.amazonaws.com", "error_code": "AccessDenied"},
                ]
            },
        }

        result = self.sanitizer.sanitize(context)

        self.assertEqual(result["context"]["cloudtrail"], [
            {"event_name": "StopInstances", "service": "ec2.amazonaws.com", "error_code": None},
            {"event_name": "StartInstances", "service": "ec2.amazonaws.com", "error_code": "AccessDenied"},
        ])

    def test_empty_events_passes_through(self):
        context = {"resource_type": "EC2 Instance", "context": {"cloudtrail": []}}

        result = self.sanitizer.sanitize(context)

        self.assertEqual(result["context"]["cloudtrail"], [])


class TestSanitizeLoadBalancer(unittest.TestCase):

    def setUp(self):
        self.sanitizer = Sanitizer()

    def test_dispatches_on_resource_type_and_drops_network_fields(self):
        context = {
            "resource_type": "Load Balancer",
            "context": {
                "alb_name": "app/my-alb/abc123",
                "state": "active",
                "dns_name": "my-alb-123.us-east-1.elb.amazonaws.com",
                "vpc_id": "vpc-0123456789",
                "scheme": "internet-facing",
                "port": 443,
                "MetricTrends": {
                    "RequestCount": {"latest": 120},
                    "HTTPCode_Target_5XX_Count": {"latest": 3},
                },
                "target_groups": [
                    {
                        "target_group_name": "tg-1",
                        "healthy_hosts": 2,
                        "unhealthy_hosts": 0,
                        "MetricTrends": {},
                        "targets": [
                            {"instance_id": "i-1", "health": "healthy", "reason": None, "description": None},
                        ],
                    }
                ],
            },
        }

        result = self.sanitizer.sanitize(context)

        self.assertNotIn("dns_name", result["context"])
        self.assertNotIn("vpc_id", result["context"])
        self.assertNotIn("scheme", result["context"])
        self.assertNotIn("port", result["context"])
        self.assertEqual(result["context"]["alb_name"], "app/my-alb/abc123")
        self.assertEqual(result["context"]["metrics"]["request_count"], {"latest": 120})
        self.assertNotIn("http_4xx", result["context"]["metrics"])
        self.assertEqual(result["context"]["target_groups"][0]["healthy_hosts"], 2)
        self.assertEqual(result["context"]["target_groups"][0]["targets"][0]["instance_id"], "i-1")

    def test_target_group_trend_overrides_plain_count(self):
        context = {
            "resource_type": "Load Balancer",
            "context": {
                "alb_name": "app/my-alb/abc123",
                "state": "active",
                "MetricTrends": {},
                "target_groups": [
                    {
                        "target_group_name": "tg-1",
                        "healthy_hosts": 2,
                        "MetricTrends": {"HealthyHostCount": {"latest": 5, "average": 4}},
                        "targets": [],
                    }
                ],
            },
        }

        result = self.sanitizer.sanitize(context)

        self.assertEqual(
            result["context"]["target_groups"][0]["healthy_hosts"],
            {"latest": 5, "average": 4},
        )


class TestSanitizeAutoScalingGroup(unittest.TestCase):

    def setUp(self):
        self.sanitizer = Sanitizer()

    def test_dispatches_on_resource_type_and_drops_scaling_policies(self):
        context = {
            "resource_type": "Auto Scaling Group",
            "context": {
                "asg_name": "my-asg",
                "min_size": 1,
                "max_size": 5,
                "desired_capacity": 2,
                "health_check_type": "EC2",
                "availability_zones": ["us-east-1a", "us-east-1b"],
                "scaling_policies": [{"policy_name": "scale-up"}],
                "MetricTrends": {},
                "instances": [
                    {"instance_id": "i-1", "lifecycle_state": "InService", "health_status": "Healthy", "az": "us-east-1a"},
                ],
                "scaling_activities": [
                    {"status": "Successful", "description": "Launching instance", "activity_id": "abc"},
                ],
            },
        }

        result = self.sanitizer.sanitize(context)

        self.assertNotIn("availability_zones", result["context"])
        self.assertNotIn("scaling_policies", result["context"])
        self.assertEqual(result["context"]["desired_capacity"], 2)
        self.assertEqual(result["context"]["instances"], [
            {"instance_id": "i-1", "lifecycle_state": "InService", "health_status": "Healthy"},
        ])
        self.assertEqual(result["context"]["scaling_activities"], [
            {"status": "Successful", "description": "Launching instance"},
        ])

    def test_desired_capacity_falls_back_when_no_trend(self):
        context = {
            "resource_type": "Auto Scaling Group",
            "context": {
                "asg_name": "my-asg",
                "min_size": 1,
                "max_size": 5,
                "desired_capacity": 3,
                "health_check_type": "EC2",
                "MetricTrends": {"DesiredCapacity": {"latest": 4}},
                "instances": [],
                "scaling_activities": [],
            },
        }

        result = self.sanitizer.sanitize(context)

        self.assertEqual(result["context"]["desired_capacity"], {"latest": 4})


if __name__ == "__main__":
    unittest.main()
