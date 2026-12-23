"""
Tests for the async job wrapper added to api/follow_up_manager.py
(issue #8): FollowUpManager.start_ask()/get_job_status(). The ~60s
Gemini call used to run inside the FastAPI request itself, holding a
Starlette threadpool thread the whole time; now start_ask() launches it
on its own thread and returns {job_id, status} almost instantly, and
get_job_status() polls it to a terminal state.

ask() itself (what runs inside the background thread) is unchanged and
already covered by tests/cost_explorer/test_followup_cost_optimization.py
- this file only covers the NEW start_ask()/_run_ask_job()/
get_job_status() wiring around it, with the same LLMEngine-boundary
faking and report/context stubbing that file established, duplicated
here rather than imported (test modules in this repo are not shared
libraries - every other test file in this suite does the same).
"""
import json
import time
import unittest
from unittest.mock import MagicMock

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path + datetime.UTC shim

from api.follow_up_manager import FollowUpManager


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
    return {
        "resource_type": "EC2",
        "instance_id": "i-0abc",
        "context": {
            "cloudwatch": {
                "State": None,
                "MetricTrends": {"CPU": {"U": "percent", "latest": 97, "minimum": 5, "maximum": 97, "average": 42}},
            },
        },
    }


class _Patcher:
    """Minimal setattr/restore helper - avoids pulling in pytest's
    monkeypatch fixture just for a handful of module attributes, so this
    stays a plain unittest.TestCase like test_async_refresh.py."""

    def __init__(self):
        self._originals = []

    def set(self, obj, name, value):
        self._originals.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def restore(self):
        for obj, name, original in reversed(self._originals):
            setattr(obj, name, original)


class TestFollowUpManagerAsync(unittest.TestCase):

    def setUp(self):
        self.manager = FollowUpManager()

        self.engine = MagicMock()
        self.engine.analyze.return_value = json.dumps({
            "answer": "because X", "confidence": "HIGH", "evidence_used": [],
            "uncertainties": [], "follow_up_needed": False,
        })
        self.manager._engine = self.engine

        import api.follow_up_manager as fum
        self.fum = fum
        self.session = {"investigation_id": "run_1__i-0abc", "conversation": []}

        def _append_turn(inv_id, user_msg, assistant_msg):
            self.session["conversation"].extend([user_msg, assistant_msg])
            return self.session

        self.patcher = _Patcher()
        self.patcher.set(fum, "_read_json", lambda p: _report() if "reports" in str(p) else _context())
        self.patcher.set(fum.Path, "exists", lambda self: True)
        self.patcher.set(fum, "find_run_id_for", lambda *a, **k: None)
        self.patcher.set(fum, "load_run_summaries", lambda: [])
        self.patcher.set(fum, "mtime_dt", lambda p: None)
        self.patcher.set(fum.conversation_store, "get_or_create_session", lambda **k: self.session)
        self.patcher.set(fum.conversation_store, "recent_turns", lambda s, n: s["conversation"])
        self.patcher.set(fum.conversation_store, "append_turn", _append_turn)
        self.patcher.set(fum.conversation_store, "update_fields", lambda *a, **k: self.session)
        self.patcher.set(fum.log_investigation_store, "load_result", lambda i: None)

    def tearDown(self):
        self.patcher.restore()

    def test_start_ask_returns_immediately_with_job_id(self):
        started = time.time()
        result = self.manager.start_ask("run_1__i-0abc", "what happened?")
        elapsed = time.time() - started
        self.assertIn("job_id", result)
        self.assertEqual(result["status"], "QUEUED")
        self.assertLess(elapsed, 0.5, "start_ask must return immediately, not block on the Gemini call")

    def test_full_lifecycle_reaches_completed_with_result(self):
        result = self.manager.start_ask("run_1__i-0abc", "what happened?")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["result"]["answer"], "because X")
        self.assertIsNone(final["error"])
        self.assertIsNone(final["error_status"])

    def test_empty_question_surfaces_as_failed_400(self):
        # InvalidQuestionError - raised before any file/engine access.
        result = self.manager.start_ask("run_1__i-0abc", "   ")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "FAILED")
        self.assertEqual(final["error_status"], 400)

    def test_unknown_investigation_surfaces_as_failed_404(self):
        # InvestigationNotFoundError - override the blanket Path.exists
        # stub for this one test only, so the report lookup genuinely misses.
        self.patcher.set(self.fum.Path, "exists", lambda self: False)
        result = self.manager.start_ask("run_1__i-0abc", "what happened?")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "FAILED")
        self.assertEqual(final["error_status"], 404)

    def test_gemini_failure_surfaces_as_failed_503(self):
        # _generate() wraps any engine.analyze() exception in
        # FollowUpUnavailableError - must map to 503, not a raw 500.
        self.engine.analyze.side_effect = RuntimeError("gemini exploded")
        result = self.manager.start_ask("run_1__i-0abc", "what happened?")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "FAILED")
        self.assertEqual(final["error_status"], 503)
        self.assertIn("temporarily unavailable", final["error"])

    def test_truly_unexpected_exception_surfaces_as_failed_500(self):
        # A failure outside every typed/guarded path (e.g. a conversation
        # store write) must still resolve the job - never leave it stuck
        # RUNNING - and must map to the generic 500, not one of the typed
        # statuses above.
        def _boom(*a, **k):
            raise RuntimeError("disk write failed")

        self.patcher.set(self.fum.conversation_store, "append_turn", _boom)
        result = self.manager.start_ask("run_1__i-0abc", "what happened?")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "FAILED")
        self.assertEqual(final["error_status"], 500)
        self.assertIn("disk write failed", final["error"])

    def test_get_job_status_unknown_job_id_returns_none(self):
        self.assertIsNone(self.manager.get_job_status("does-not-exist"))

    def test_two_questions_get_independent_jobs(self):
        r1 = self.manager.start_ask("run_1__i-0abc", "first question?")
        r2 = self.manager.start_ask("run_1__i-0abc", "second question?")
        self.assertNotEqual(r1["job_id"], r2["job_id"])
        f1 = _wait_for_terminal(self.manager, r1["job_id"])
        f2 = _wait_for_terminal(self.manager, r2["job_id"])
        self.assertEqual(f1["status"], "COMPLETED")
        self.assertEqual(f2["status"], "COMPLETED")


if __name__ == "__main__":
    unittest.main()
