"""
Tests for collector/cloudwatch.py::get_instances() (issue #9, part 2).

Before this fix, get_instances() made a single unpaginated
ec2.describe_instances() call. AWS caps a single describe_instances
response at roughly 1000 instances and returns a NextToken for the
rest - a fleet past that size was silently truncated, with no error
and no sign anything was missed. Fix: get_instances() now uses
ec2.get_paginator("describe_instances") and walks every page.
"""
import unittest
from unittest.mock import MagicMock

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path + datetime.UTC shim

import collector.cloudwatch as cw_mod


def _instance(instance_id, name="web"):
    return {
        "InstanceId": instance_id,
        "State": {"Name": "running"},
        "PrivateIpAddress": "10.0.0.1",
        "PublicIpAddress": "1.2.3.4",
        "Tags": [{"Key": "Name", "Value": name}],
    }


class TestGetInstancesPagination(unittest.TestCase):

    def setUp(self):
        self._orig_ec2 = cw_mod.ec2
        cw_mod.ec2 = MagicMock()

    def tearDown(self):
        cw_mod.ec2 = self._orig_ec2

    def test_single_page_still_works(self):
        paginator = MagicMock()
        paginator.paginate.return_value = [
            {"Reservations": [{"Instances": [_instance("i-1"), _instance("i-2")]}]},
        ]
        cw_mod.ec2.get_paginator.return_value = paginator

        instances = cw_mod.get_instances()

        cw_mod.ec2.get_paginator.assert_called_once_with("describe_instances")
        self.assertEqual([i["InstanceId"] for i in instances], ["i-1", "i-2"])

    def test_multiple_pages_are_all_combined(self):
        """The exact truncation bug: without pagination, only the first
        page's instances would ever be returned."""
        paginator = MagicMock()
        paginator.paginate.return_value = [
            {"Reservations": [{"Instances": [_instance("i-1")]}]},
            {"Reservations": [{"Instances": [_instance("i-2")]}]},
            {"Reservations": [{"Instances": [_instance("i-3"), _instance("i-4")]}]},
        ]
        cw_mod.ec2.get_paginator.return_value = paginator

        instances = cw_mod.get_instances()

        self.assertEqual(
            [i["InstanceId"] for i in instances],
            ["i-1", "i-2", "i-3", "i-4"],
        )

    def test_no_instances_returns_empty_list(self):
        paginator = MagicMock()
        paginator.paginate.return_value = [{"Reservations": []}]
        cw_mod.ec2.get_paginator.return_value = paginator

        self.assertEqual(cw_mod.get_instances(), [])


if __name__ == "__main__":
    unittest.main()
