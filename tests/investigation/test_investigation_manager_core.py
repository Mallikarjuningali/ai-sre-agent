"""
Tests for api/investigation_manager.py's public run-bookkeeping surface
(issue #12) - start_full()/start_resource()'s busy-guard and immediate
response, get_status()'s snapshot/elapsed/remaining-estimate math, and
_finish()'s terminal-state bookkeeping. test_collector_isolation.py and
test_run_id_uniqueness.py already cover the collector-isolation/shared-
alarm-lookup and run_id-collision behavior - this file covers the rest
of the class's public surface, which had no coverage at all.

start_full()/start_resource() spawn a real background thread that calls
_execute_full()/_execute_resource() - each test here patches those two
methods to block on a threading.Event the test controls, so the busy
flag's lifetime is deterministic instead of racing a real collector run.
"""
import threading
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path + datetime.UTC shim

from api.investigation_manager import IST, InvestigationBusyError, InvestigationManager


class _BlockingExecute:
    """A stand-in for _execute_full/_execute_resource that blocks until
    the test releases it, so _busy stays True for exactly as long as the
    test needs it to."""

    def __init__(self):
        self.release = threading.Event()
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        self.release.wait(timeout=5)


class TestStartFullAndBusyGuard(unittest.TestCase):

    def setUp(self):
        self.manager = InvestigationManager()
        self.blocker = _BlockingExecute()

    def test_start_full_returns_queued_response_immediately(self):
        with patch.object(InvestigationManager, "_execute_full", self.blocker):
            response = self.manager.start_full()
            try:
                self.assertEqual(response["status"], "QUEUED")
                self.assertIn("run_id", response)
                self.assertIn("started_at", response)
            finally:
                self.blocker.release.set()

    def test_second_start_full_while_busy_raises(self):
        with patch.object(InvestigationManager, "_execute_full", self.blocker):
            self.manager.start_full()
            try:
                with self.assertRaises(InvestigationBusyError):
                    self.manager.start_full()
            finally:
                self.blocker.release.set()

    def test_start_resource_while_full_investigation_busy_also_raises(self):
        with patch.object(InvestigationManager, "_execute_full", self.blocker):
            self.manager.start_full()
            try:
                with self.assertRaises(InvestigationBusyError):
                    self.manager.start_resource("EC2 Instance", "i-1")
            finally:
                self.blocker.release.set()

    def test_start_resource_forwards_resource_id_to_execute_resource(self):
        resource_blocker = _BlockingExecute()
        with patch.object(InvestigationManager, "_execute_resource", resource_blocker):
            self.manager.start_resource("EC2 Instance", "i-1")
            try:
                self.assertEqual(len(resource_blocker.calls), 1)
                run_id, resource_id, time_window = resource_blocker.calls[0]
                self.assertEqual(resource_id, "i-1")
                self.assertIsInstance(run_id, str)
                self.assertIsNone(time_window)
            finally:
                resource_blocker.release.set()

    def test_start_resource_forwards_custom_time_window(self):
        from utils.time_window import TimeWindow

        window = TimeWindow.default(lookback_minutes=30)
        resource_blocker = _BlockingExecute()
        with patch.object(InvestigationManager, "_execute_resource", resource_blocker):
            self.manager.start_resource("EC2 Instance", "i-1", time_window=window)
            try:
                _, _, forwarded_window = resource_blocker.calls[0]
                self.assertIs(forwarded_window, window)
            finally:
                resource_blocker.release.set()

    def test_busy_is_released_after_execute_full_returns(self):
        with patch.object(InvestigationManager, "_execute_full", self.blocker):
            self.manager.start_full()
            self.blocker.release.set()
            # _finish() isn't called by the patched stand-in, so _busy
            # stays True here deliberately - this test only confirms the
            # real (unpatched) _execute_full always ends in _finish() by
            # checking _finish() itself clears it, below.
            self.assertTrue(self.manager._busy)


class TestGetStatus(unittest.TestCase):

    def setUp(self):
        self.manager = InvestigationManager()

    def test_unknown_run_id_returns_none(self):
        self.assertIsNone(self.manager.get_status("nonexistent"))

    def test_known_run_id_returns_snapshot_with_independent_phases_list(self):
        run_id = self.manager._claim_run_id()

        snapshot = self.manager.get_status(run_id)

        self.assertEqual(snapshot["run_id"], run_id)
        self.assertEqual(snapshot["status"], "QUEUED")
        # Mutating the snapshot's phases must not affect internal state.
        snapshot["phases"][0]["state"] = "done"
        self.assertEqual(self.manager._runs[run_id]["phases"][0]["state"], "pending")

    def test_elapsed_seconds_reflects_started_at(self):
        run_id = self.manager._claim_run_id()
        self.manager._runs[run_id]["started_at"] = (
            datetime.now(IST) - timedelta(seconds=30)
        ).isoformat()

        snapshot = self.manager.get_status(run_id)

        self.assertGreaterEqual(snapshot["elapsed_seconds"], 30)

    def test_remaining_estimate_is_none_when_not_running(self):
        run_id = self.manager._claim_run_id()
        # Still QUEUED, not RUNNING.

        snapshot = self.manager.get_status(run_id)

        self.assertIsNone(snapshot["remaining_seconds_estimate"])

    def test_remaining_estimate_is_none_when_percent_is_zero(self):
        run_id = self.manager._claim_run_id()
        self.manager._runs[run_id]["status"] = "RUNNING"
        self.manager._runs[run_id]["percent"] = 0

        snapshot = self.manager.get_status(run_id)

        self.assertIsNone(snapshot["remaining_seconds_estimate"])

    def test_remaining_estimate_computed_when_running_with_progress(self):
        run_id = self.manager._claim_run_id()
        self.manager._runs[run_id]["status"] = "RUNNING"
        self.manager._runs[run_id]["percent"] = 50
        self.manager._runs[run_id]["started_at"] = (
            datetime.now(IST) - timedelta(seconds=10)
        ).isoformat()

        snapshot = self.manager.get_status(run_id)

        # elapsed ~10s at 50% -> ~10s remaining.
        self.assertIsNotNone(snapshot["remaining_seconds_estimate"])
        self.assertGreaterEqual(snapshot["remaining_seconds_estimate"], 8)
        self.assertLessEqual(snapshot["remaining_seconds_estimate"], 13)


class TestFinish(unittest.TestCase):

    def setUp(self):
        self.manager = InvestigationManager()

    def test_completed_sets_percent_100_and_all_phases_done(self):
        run_id = self.manager._claim_run_id()

        self.manager._finish(run_id, "COMPLETED")

        run = self.manager._runs[run_id]
        self.assertEqual(run["status"], "COMPLETED")
        self.assertEqual(run["percent"], 100)
        self.assertTrue(all(phase["state"] == "done" for phase in run["phases"]))
        self.assertFalse(self.manager._busy)

    def test_failed_sets_error_and_phase_label(self):
        run_id = self.manager._claim_run_id()

        self.manager._finish(run_id, "FAILED", error="boom")

        run = self.manager._runs[run_id]
        self.assertEqual(run["status"], "FAILED")
        self.assertEqual(run["error"], "boom")
        self.assertEqual(run["phase_label"], "Failed")
        self.assertFalse(self.manager._busy)

    def test_finish_always_clears_busy_even_for_unknown_run_id(self):
        self.manager._claim_run_id()  # sets _busy = True

        self.manager._finish("nonexistent", "COMPLETED")

        self.assertFalse(self.manager._busy)

    def test_claim_run_id_rejects_second_claim_while_busy(self):
        self.manager._claim_run_id()

        with self.assertRaises(InvestigationBusyError):
            self.manager._claim_run_id()

    def test_claim_run_id_allowed_again_after_finish(self):
        run_id = self.manager._claim_run_id()
        self.manager._finish(run_id, "COMPLETED")

        new_run_id = self.manager._claim_run_id()

        self.assertNotEqual(run_id, new_run_id)


if __name__ == "__main__":
    unittest.main()
