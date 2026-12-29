"""
Tests for the async job wrapper added to api/log_investigation_manager.py
(issue #8): LogInvestigationManager.start_investigate()/get_job_status().
The ~90s AWS-logs-fetch + Gemini call used to run inside the FastAPI
request itself, holding a Starlette threadpool thread the whole time;
now start_investigate() launches it on its own thread and returns
{job_id, status} almost instantly, and get_job_status() polls it to a
terminal state.

investigate() itself is otherwise unchanged. The real log-source fetch
(_fetch_ec2_events, boto3-backed) is stubbed to "unavailable" so this
file never touches AWS - only the job-tracking wiring and the
exception -> error_status mapping are under test here.
"""
import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path + datetime.UTC shim

from api.log_investigation_manager import (
    LogInvestigationManager,
    LogInvestigationWindowTooOldError,
    _reject_if_window_too_old,
)


def _wait_for_terminal(manager, job_id, timeout=5.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = manager.get_job_status(job_id)
        if last and last["status"] in ("COMPLETED", "FAILED"):
            return last
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} never reached a terminal state; last={last}")


def _report():
    return {
        "severity": "HIGH", "confidence": "HIGH",
        "summary": "CPU spiked", "root_cause": "runaway process",
        "evidence": [{"signal": "cpu"}], "recommendations": ["scale"],
    }


def _context():
    return {"resource_type": "EC2", "instance_id": "i-0abc", "context": {}}


class _Patcher:
    def __init__(self):
        self._originals = []

    def set(self, obj, name, value):
        self._originals.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def restore(self):
        for obj, name, original in reversed(self._originals):
            setattr(obj, name, original)


class TestLogInvestigationManagerAsync(unittest.TestCase):

    def setUp(self):
        self.manager = LogInvestigationManager()

        import api.log_investigation_manager as lim
        self.lim = lim

        self.saved_results = []

        def _save_result(**kwargs):
            self.saved_results.append(kwargs)

        self.patcher = _Patcher()
        self.patcher.set(lim, "_read_json", lambda p: _report() if "reports" in str(p) else _context())
        self.patcher.set(lim.Path, "exists", lambda self: True)
        self.patcher.set(lim, "find_run_id_for", lambda *a, **k: None)
        self.patcher.set(lim, "load_run_summaries", lambda: [])
        self.patcher.set(lim, "mtime_dt", lambda p: None)
        # No real log source available - skips build_evidence_package's
        # heavier event-reduction path entirely, same as a real resource
        # with no wired log source (see the "unavailable" case already
        # observed live for this app).
        self.patcher.set(lim, "_fetch_ec2_events", lambda *a, **k: ([], "unavailable", "stub: no log source", [], False))
        self.patcher.set(lim.log_investigation_store, "save_result", _save_result)

        from llm.llm_engine import LLMEngine
        self.patcher.set(LLMEngine, "__init__", lambda self: None)
        self.patcher.set(LLMEngine, "analyze", lambda self, prompt: json.dumps({
            "materially_changes_rca": False, "updated_root_cause": None,
            "established_by_logs": [], "uncertainty": [],
        }))

    def tearDown(self):
        self.patcher.restore()

    def test_start_investigate_returns_immediately_with_job_id(self):
        started = time.time()
        result = self.manager.start_investigate("run_1__i-0abc")
        elapsed = time.time() - started
        self.assertIn("job_id", result)
        self.assertEqual(result["status"], "QUEUED")
        self.assertLess(elapsed, 0.5, "start_investigate must return immediately, not block on AWS/Gemini")

    def test_full_lifecycle_reaches_completed_with_result(self):
        result = self.manager.start_investigate("run_1__i-0abc")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["result"]["resource_id"], "i-0abc")
        self.assertEqual(final["result"]["evidence_package"]["log_source"], "unavailable")
        self.assertIsNone(final["error"])
        self.assertEqual(len(self.saved_results), 1, "investigate() must persist before returning COMPLETED")

    def test_unknown_investigation_surfaces_as_failed_404(self):
        self.patcher.set(self.lim.Path, "exists", lambda self: False)
        result = self.manager.start_investigate("run_1__i-0abc")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "FAILED")
        self.assertEqual(final["error_status"], 404)

    def test_unsupported_resource_type_surfaces_as_failed_400(self):
        self.patcher.set(
            self.lim, "_read_json",
            lambda p: _report() if "reports" in str(p) else {"resource_type": "RDS", "instance_id": "db-0abc"},
        )
        result = self.manager.start_investigate("run_1__i-0abc")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "FAILED")
        self.assertEqual(final["error_status"], 400)

    def test_gemini_failure_surfaces_as_failed_503(self):
        from llm.llm_engine import LLMEngine

        def _boom(self, prompt):
            raise RuntimeError("gemini exploded")

        self.patcher.set(LLMEngine, "analyze", _boom)
        result = self.manager.start_investigate("run_1__i-0abc")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "FAILED")
        self.assertEqual(final["error_status"], 503)

    def test_truly_unexpected_exception_surfaces_as_failed_502(self):
        # A genuine AWS failure during the real log fetch (not one of the
        # typed conditions above) - investigate()'s own bare `except
        # Exception` wraps it as "Log investigation failed: ...", mapped
        # to 502 (matches the old synchronous route's own AWS-failure
        # status) - never left stuck RUNNING.
        def _boom(*a, **k):
            raise RuntimeError("boto3 describe_log_groups failed")

        self.patcher.set(self.lim, "_fetch_ec2_events", _boom)
        result = self.manager.start_investigate("run_1__i-0abc")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "FAILED")
        self.assertEqual(final["error_status"], 502)
        self.assertIn("boto3 describe_log_groups failed", final["error"])

    def test_get_job_status_unknown_job_id_returns_none(self):
        self.assertIsNone(self.manager.get_job_status("does-not-exist"))

    def test_window_older_than_seven_days_surfaces_as_failed_400(self):
        old_start = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        self.patcher.set(
            self.lim, "_read_json",
            lambda p: _report() if "reports" in str(p) else {
                "resource_type": "EC2", "instance_id": "i-0abc",
                "context": {"requested_time_window": {"start": old_start, "end": old_start}},
            },
        )
        result = self.manager.start_investigate("run_1__i-0abc")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "FAILED")
        self.assertEqual(final["error_status"], 400)
        self.assertIn("7 days", final["error"])

    def test_window_within_seven_days_still_completes(self):
        recent_start = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        self.patcher.set(
            self.lim, "_read_json",
            lambda p: _report() if "reports" in str(p) else {
                "resource_type": "EC2", "instance_id": "i-0abc",
                "context": {"requested_time_window": {"start": recent_start, "end": recent_start}},
            },
        )
        result = self.manager.start_investigate("run_1__i-0abc")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "COMPLETED")


class TestRejectIfWindowTooOld(unittest.TestCase):
    """Direct unit tests for _reject_if_window_too_old() - the function
    the async flow above exercises end-to-end; these isolate its own
    boundary behavior without any threading/job machinery."""

    def test_no_requested_time_window_passes(self):
        _reject_if_window_too_old({"context": {}})  # must not raise

    def test_missing_context_key_passes(self):
        _reject_if_window_too_old({})  # must not raise

    def test_window_exactly_at_cap_passes(self):
        start = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        _reject_if_window_too_old({"context": {"requested_time_window": {"start": start}}})

    def test_window_past_cap_raises(self):
        start = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        with self.assertRaises(LogInvestigationWindowTooOldError):
            _reject_if_window_too_old({"context": {"requested_time_window": {"start": start}}})


if __name__ == "__main__":
    unittest.main()
