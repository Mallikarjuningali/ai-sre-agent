"""
Route-level tests for POST /investigation/resource's new optional
start_time/end_time fields (Single Resource Investigation's custom
time-window feature - see utils/time_window.py). Covers only the
route's own parsing/validation; InvestigationManager.start_resource()'s
forwarding of a given TimeWindow is covered separately in
tests/investigation/test_investigation_manager_core.py.

Uses the same Python-3.9-sandbox-compatibility module stub and
TestClient conventions as tests/cost_explorer/test_api.py and
tests/investigation/test_api_follow_up_logs_routes.py - api.app's own
`manager` becomes a stub with no AWS-touching __init__, so every test
here either never reaches manager.start_resource() (the validation-
failure cases) or replaces it with a MagicMock first (the success case).
"""
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path + datetime.UTC shim

# --- Python 3.9 sandbox compatibility shim (see tests/cost_explorer/test_api.py's
# --- module docstring for the full rationale) ---
_stub = types.ModuleType("api.investigation_manager")


class _StubInvestigationManager:
    def __init__(self):
        pass


class _StubBusyError(Exception):
    pass


_stub.InvestigationManager = _StubInvestigationManager
_stub.InvestigationBusyError = _StubBusyError
sys.modules["api.investigation_manager"] = _stub

from fastapi.testclient import TestClient  # noqa: E402

import api.app as app_mod  # noqa: E402

TEST_API_KEY = "time-window-route-test-key"


def _authenticated_client() -> TestClient:
    client = TestClient(app_mod.app)
    client.headers["Authorization"] = f"Bearer {TEST_API_KEY}"
    return client


class TestResourceInvestigationTimeWindowRoute(unittest.TestCase):

    def setUp(self):
        import os
        os.environ["AEGISOPS_REST_API_KEY"] = TEST_API_KEY
        self.client = _authenticated_client()
        self._original_start_resource = getattr(app_mod.manager, "start_resource", None)
        app_mod.manager.start_resource = MagicMock(return_value={"status": "QUEUED", "run_id": "r-1"})

    def tearDown(self):
        if self._original_start_resource is not None:
            app_mod.manager.start_resource = self._original_start_resource

    def _iso(self, dt):
        return dt.isoformat()

    def test_no_window_given_forwards_none(self):
        response = self.client.post(
            "/investigation/resource",
            json={"resource_type": "EC2 Instance", "resource_id": "i-1"},
        )
        self.assertEqual(response.status_code, 200)
        app_mod.manager.start_resource.assert_called_once_with("EC2 Instance", "i-1", time_window=None)

    def test_only_start_time_given_is_rejected(self):
        now = datetime.now(timezone.utc)
        response = self.client.post(
            "/investigation/resource",
            json={
                "resource_type": "EC2 Instance",
                "resource_id": "i-1",
                "start_time": self._iso(now - timedelta(hours=1)),
            },
        )
        self.assertEqual(response.status_code, 400)
        app_mod.manager.start_resource.assert_not_called()

    def test_only_end_time_given_is_rejected(self):
        now = datetime.now(timezone.utc)
        response = self.client.post(
            "/investigation/resource",
            json={
                "resource_type": "EC2 Instance",
                "resource_id": "i-1",
                "end_time": self._iso(now),
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_valid_window_is_forwarded(self):
        now = datetime.now(timezone.utc)
        start = now - timedelta(hours=2)
        response = self.client.post(
            "/investigation/resource",
            json={
                "resource_type": "EC2 Instance",
                "resource_id": "i-1",
                "start_time": self._iso(start),
                "end_time": self._iso(now),
            },
        )
        self.assertEqual(response.status_code, 200)
        app_mod.manager.start_resource.assert_called_once()
        args, kwargs = app_mod.manager.start_resource.call_args
        self.assertEqual(args, ("EC2 Instance", "i-1"))
        forwarded_window = kwargs["time_window"]
        self.assertIsNotNone(forwarded_window)
        self.assertAlmostEqual(forwarded_window.duration_seconds, 7200, delta=2)

    def test_end_before_start_is_rejected(self):
        now = datetime.now(timezone.utc)
        response = self.client.post(
            "/investigation/resource",
            json={
                "resource_type": "EC2 Instance",
                "resource_id": "i-1",
                "start_time": self._iso(now),
                "end_time": self._iso(now - timedelta(hours=1)),
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_malformed_timestamp_is_rejected(self):
        response = self.client.post(
            "/investigation/resource",
            json={
                "resource_type": "EC2 Instance",
                "resource_id": "i-1",
                "start_time": "not-a-date",
                "end_time": "also-not-a-date",
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_window_too_old_for_cloudwatch_is_rejected(self):
        now = datetime.now(timezone.utc)
        response = self.client.post(
            "/investigation/resource",
            json={
                "resource_type": "EC2 Instance",
                "resource_id": "i-1",
                "start_time": self._iso(now - timedelta(days=500)),
                "end_time": self._iso(now - timedelta(days=499)),
            },
        )
        self.assertEqual(response.status_code, 400)
        app_mod.manager.start_resource.assert_not_called()

    def test_window_too_old_for_cloudtrail_is_rejected(self):
        """100 days back is still within CloudWatch's 455-day retention
        but past CloudTrail Event History's 90-day retention - the route
        must reject it (no custom window at all is better than silently
        collecting CloudWatch metrics for a window CloudTrail can never
        return anything for)."""
        now = datetime.now(timezone.utc)
        response = self.client.post(
            "/investigation/resource",
            json={
                "resource_type": "EC2 Instance",
                "resource_id": "i-1",
                "start_time": self._iso(now - timedelta(days=100)),
                "end_time": self._iso(now - timedelta(days=99)),
            },
        )
        self.assertEqual(response.status_code, 400)
        app_mod.manager.start_resource.assert_not_called()


if __name__ == "__main__":
    unittest.main()
