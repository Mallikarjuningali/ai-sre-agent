"""
Tests for collector/cloudtrail.py::main() (issue #9, part 5).

alb.json/autoscaling.json already carry a "timestamp" field that
context_builder.py::ContextBuilder.load_json() uses to reject stale
collector output left over from a previous run (see that method's
docstring). cloudtrail.json never had one, so a stale cloudtrail.json
(e.g. because this run's own cloudtrail collector failed before
overwriting it - now a real possibility now that collector failures
are isolated per issue #9 part 3) would be silently treated as current
and mixed into a new run instead of being rejected as stale.

Also covers the duplicate dead `def main()` that used to precede the
real one in this file (removed as part of the same edit).
"""
import json
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path + datetime.UTC shim

import collector.cloudtrail as ct_mod


def _event(event_name="RunInstances"):
    return {
        "EventTime": datetime(2026, 1, 1, 10, 0),
        "EventName": event_name,
        "Username": "alice",
        "CloudTrailEvent": json.dumps({
            "eventSource": "ec2.amazonaws.com",
            "awsRegion": "us-east-1",
            "sourceIPAddress": "1.2.3.4",
            "userAgent": "console",
            "readOnly": False,
        }),
    }


class TestMainWritesTimestamp(unittest.TestCase):

    def test_written_payload_includes_parseable_timestamp(self):
        with patch.object(ct_mod, "discover_events", return_value=[_event()]), \
             patch.object(ct_mod, "write_json") as mock_write:

            ct_mod.main()

        mock_write.assert_called_once()
        filename, payload = mock_write.call_args[0]

        self.assertEqual(filename, "cloudtrail.json")
        self.assertIn("timestamp", payload)
        # Must be a real, parseable ISO timestamp - not just any truthy value.
        datetime.fromisoformat(payload["timestamp"])
        self.assertEqual(len(payload["resources"]), 1)

    def test_only_one_main_is_defined(self):
        """Regression guard for the duplicate `def main()` this file used
        to have - the first definition was dead code, silently shadowed
        by the second. Removed as part of this fix; make sure it stays
        gone rather than silently coming back."""
        import inspect
        import collector.cloudtrail as fresh_ct_mod

        source = inspect.getsource(fresh_ct_mod)
        self.assertEqual(source.count("def main("), 1)


if __name__ == "__main__":
    unittest.main()
