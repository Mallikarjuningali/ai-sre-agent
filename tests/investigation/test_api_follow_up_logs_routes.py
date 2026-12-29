"""
Route-level tests for the issue #8 async conversion of
POST /investigation/{id}/follow-up and POST /investigation/{id}/logs in
api/app.py, plus their new GET .../jobs/{job_id} poll endpoints.

Exercises the real FastAPI routes end-to-end (TestClient -> real
FollowUpManager/LogInvestigationManager -> real background thread),
with only the AWS/Gemini/disk boundaries faked - the same technique
tests/investigation/test_follow_up_manager_async.py and
test_log_investigation_manager_async.py use at the manager level, and
the same TestClient/auth/sandbox-shim conventions
tests/cost_explorer/test_api.py already established for this app.

What a request without the API key gets (401) is the security suite's
job (tests/security/test_api_authentication.py) - not retested here.
"""
import json
import os
import sys
import types
import unittest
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

from api.auth import API_KEY_ENV_VAR  # noqa: E402

import api.app as app_mod  # noqa: E402
from api.follow_up_manager import FollowUpManager  # noqa: E402
from api.log_investigation_manager import LogInvestigationManager  # noqa: E402

TEST_API_KEY = "investigation-test-key"


def _authenticated_client() -> TestClient:
    client = TestClient(app_mod.app)
    client.headers["Authorization"] = f"Bearer {TEST_API_KEY}"
    return client


def _wait_for_terminal(client, status_url, timeout=5.0):
    import time as _time
    deadline = _time.time() + timeout
    last = None
    while _time.time() < deadline:
        resp = client.get(status_url)
        if resp.status_code == 200:
            last = resp.json()
            if last["status"] in ("COMPLETED", "FAILED"):
                return last
        _time.sleep(0.02)
    raise AssertionError(f"{status_url} never reached a terminal state; last={last}")


class _Patcher:
    def __init__(self):
        self._originals = []

    def set(self, obj, name, value):
        self._originals.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def restore(self):
        for obj, name, original in reversed(self._originals):
            setattr(obj, name, original)


def _report():
    return {
        "severity": "HIGH", "confidence": "HIGH",
        "summary": "CPU spiked", "root_cause": "runaway process",
        "evidence": [{"signal": "cpu"}], "recommendations": ["scale"],
    }


def _context():
    # Matches llm/sanitizer.py::sanitize_cloudwatch's real input shape -
    # same fixture tests/cost_explorer/test_followup_cost_optimization.py
    # and tests/investigation/test_follow_up_manager_async.py already use.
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


class TestFollowUpRoutesAsync(unittest.TestCase):

    def setUp(self):
        os.environ[API_KEY_ENV_VAR] = TEST_API_KEY
        self.client = _authenticated_client()

        self._orig_manager = app_mod.follow_up_manager
        app_mod.follow_up_manager = FollowUpManager()
        self.engine = MagicMock()
        self.engine.analyze.return_value = json.dumps({
            "answer": "because X", "confidence": "HIGH", "evidence_used": [],
            "uncertainties": [], "follow_up_needed": False,
        })
        app_mod.follow_up_manager._engine = self.engine

        import api.follow_up_manager as fum
        session = {"investigation_id": "run_1__i-0abc", "conversation": []}

        def _append_turn(inv_id, user_msg, assistant_msg):
            session["conversation"].extend([user_msg, assistant_msg])
            return session

        self.patcher = _Patcher()
        self.patcher.set(fum, "_read_json", lambda p: _report() if "reports" in str(p) else _context())
        self.patcher.set(fum.Path, "exists", lambda self: True)
        self.patcher.set(fum, "find_run_id_for", lambda *a, **k: None)
        self.patcher.set(fum, "load_run_summaries", lambda: [])
        self.patcher.set(fum, "mtime_dt", lambda p: None)
        self.patcher.set(fum.conversation_store, "get_or_create_session", lambda **k: session)
        self.patcher.set(fum.conversation_store, "recent_turns", lambda s, n: s["conversation"])
        self.patcher.set(fum.conversation_store, "append_turn", _append_turn)
        self.patcher.set(fum.conversation_store, "update_fields", lambda *a, **k: session)
        self.patcher.set(fum.log_investigation_store, "load_result", lambda i: None)

    def tearDown(self):
        self.patcher.restore()
        app_mod.follow_up_manager = self._orig_manager

    def test_post_follow_up_returns_job_id_immediately(self):
        resp = self.client.post(
            "/investigation/run_1__i-0abc/follow-up", json={"question": "what happened?"}
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn("job_id", body)
        self.assertEqual(body["status"], "QUEUED")
        # The answer must NOT be in the synchronous response - it only
        # arrives via the job poll below.
        self.assertNotIn("answer", body)

    def test_follow_up_job_completes_and_status_reports_result(self):
        job_id = self.client.post(
            "/investigation/run_1__i-0abc/follow-up", json={"question": "what happened?"}
        ).json()["job_id"]
        final = _wait_for_terminal(self.client, f"/investigation/run_1__i-0abc/follow-up/jobs/{job_id}")
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["result"]["answer"], "because X")

    def test_follow_up_job_failure_reports_as_200_with_error_status_field(self):
        # Mirrors GET /investigation/status/{run_id}'s own convention:
        # a FAILED job is still a 200 response, with the real status
        # folded into the body - not an HTTP error on the poll itself.
        job_id = self.client.post(
            "/investigation/run_1__i-0abc/follow-up", json={"question": "   "}
        ).json()["job_id"]
        final = _wait_for_terminal(self.client, f"/investigation/run_1__i-0abc/follow-up/jobs/{job_id}")
        self.assertEqual(final["status"], "FAILED")
        self.assertEqual(final["error_status"], 400)

    def test_follow_up_job_status_unknown_job_id_returns_404(self):
        resp = self.client.get("/investigation/run_1__i-0abc/follow-up/jobs/no-such-job")
        self.assertEqual(resp.status_code, 404)


class TestLogInvestigationRoutesAsync(unittest.TestCase):

    def setUp(self):
        os.environ[API_KEY_ENV_VAR] = TEST_API_KEY
        self.client = _authenticated_client()

        self._orig_manager = app_mod.log_investigation_manager
        app_mod.log_investigation_manager = LogInvestigationManager()

        import api.log_investigation_manager as lim
        self.patcher = _Patcher()
        self.patcher.set(lim, "_read_json", lambda p: _report() if "reports" in str(p) else {"resource_type": "EC2", "instance_id": "i-0abc", "context": {}})
        self.patcher.set(lim.Path, "exists", lambda self: True)
        self.patcher.set(lim, "find_run_id_for", lambda *a, **k: None)
        self.patcher.set(lim, "load_run_summaries", lambda: [])
        self.patcher.set(lim, "mtime_dt", lambda p: None)
        self.patcher.set(lim, "_fetch_ec2_events", lambda *a, **k: ([], "unavailable", "stub: no log source", [], False))
        self.patcher.set(lim.log_investigation_store, "save_result", lambda **k: None)

        from llm.llm_engine import LLMEngine
        self.patcher.set(LLMEngine, "__init__", lambda self: None)
        self.patcher.set(LLMEngine, "analyze", lambda self, prompt: json.dumps({
            "materially_changes_rca": False, "updated_root_cause": None,
            "established_by_logs": [], "uncertainty": [],
        }))

    def tearDown(self):
        self.patcher.restore()
        app_mod.log_investigation_manager = self._orig_manager

    def test_post_logs_returns_job_id_immediately(self):
        resp = self.client.post("/investigation/run_1__i-0abc/logs")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn("job_id", body)
        self.assertEqual(body["status"], "QUEUED")
        self.assertNotIn("evidence_package", body)

    def test_logs_job_completes_and_status_reports_result(self):
        job_id = self.client.post("/investigation/run_1__i-0abc/logs").json()["job_id"]
        final = _wait_for_terminal(self.client, f"/investigation/run_1__i-0abc/logs/jobs/{job_id}")
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["result"]["resource_id"], "i-0abc")

    def test_logs_job_status_unknown_job_id_returns_404(self):
        resp = self.client.get("/investigation/run_1__i-0abc/logs/jobs/no-such-job")
        self.assertEqual(resp.status_code, 404)


if __name__ == "__main__":
    unittest.main()
