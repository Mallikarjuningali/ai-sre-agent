"""
Tests for api/remediation_manager.py: the propose() -> approve_and_execute()/
reject() lifecycle and its async job wrappers. Mirrors
tests/investigation/test_log_investigation_manager_async.py's own
patching style. Every AWS-facing call (collector/remediation.py) and
the persistence layer (utils/remediation_store.py) is stubbed - this
file never touches AWS or disk, only the validation/job-wiring/audit-
trail logic that is this feature's own responsibility.
"""
import json
import time
import unittest

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

import api.remediation_manager as rm
from api.remediation_manager import RemediationManager
from collector.remediation import RemediationExecutionError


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
        "summary": "disk full", "root_cause": "log volume exhausted /var",
        "evidence": [{"signal": "disk"}], "recommendations": ["clear logs"],
    }


def _ec2_context():
    return {"resource_type": "EC2", "instance_id": "i-0abc"}


def _asg_context():
    return {"resource_type": "Auto Scaling Group", "asg_name": "asg-1"}


class _Patcher:
    def __init__(self):
        self._originals = []

    def set(self, obj, name, value):
        self._originals.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def restore(self):
        for obj, name, original in reversed(self._originals):
            setattr(obj, name, original)


class _InMemoryStore:
    """Minimal in-memory stand-in for utils/remediation_store.py's
    append-only API, keyed by investigation_id."""

    def __init__(self):
        self._by_investigation = {}

    def append_proposal(self, investigation_id, proposal_id, run_id, resource_id, resource_type, action, params, reason):
        record = {
            "proposal_id": proposal_id, "run_id": run_id, "resource_id": resource_id,
            "resource_type": resource_type, "action": action, "params": params, "reason": reason,
            "status": "proposed", "execution_result": None,
        }
        self._by_investigation.setdefault(investigation_id, []).append(record)
        return record

    def get_proposal(self, investigation_id, proposal_id):
        for record in self._by_investigation.get(investigation_id, []):
            if record["proposal_id"] == proposal_id:
                return record
        return None

    def update_proposal(self, investigation_id, proposal_id, status, execution_result=None):
        record = self.get_proposal(investigation_id, proposal_id)
        if record is None:
            return None
        record["status"] = status
        if execution_result is not None:
            record["execution_result"] = execution_result
        return record

    def list_proposals(self, investigation_id):
        return list(self._by_investigation.get(investigation_id, []))


class TestRemediationManagerPropose(unittest.TestCase):

    def setUp(self):
        self.manager = RemediationManager()
        self.store = _InMemoryStore()

        self.patcher = _Patcher()
        self.patcher.set(rm, "_read_json", lambda p: _report() if "reports" in str(p) else _ec2_context())
        self.patcher.set(rm.Path, "exists", lambda self: True)
        self.patcher.set(rm, "find_run_id_for", lambda *a, **k: None)
        self.patcher.set(rm, "load_run_summaries", lambda: [])
        self.patcher.set(rm, "mtime_dt", lambda p: None)
        self.patcher.set(rm, "remediation_store", self.store)
        self.patcher.set(rm.remediation_collector, "discover_running_services", lambda instance_id: ["nginx.service"])
        self.patcher.set(rm.remediation_collector, "get_asg_bounds", lambda asg_name: (1, 5))

        from llm.llm_engine import LLMEngine
        self.patcher.set(LLMEngine, "__init__", lambda self: None)
        self.patcher.set(LLMEngine, "analyze", lambda self, prompt: json.dumps({
            "action": "restart_service", "params": {"service_name": "nginx.service"},
            "reason": "nginx appears to be the failing process.",
        }))

    def tearDown(self):
        self.patcher.restore()

    def test_start_propose_returns_immediately_with_job_id(self):
        started = time.time()
        result = self.manager.start_propose("run_1__i-0abc")
        elapsed = time.time() - started
        self.assertIn("job_id", result)
        self.assertEqual(result["status"], "QUEUED")
        self.assertLess(elapsed, 0.5)

    def test_valid_proposal_completes_and_is_persisted(self):
        result = self.manager.start_propose("run_1__i-0abc")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["result"]["action"], "restart_service")
        self.assertEqual(final["result"]["params"], {"service_name": "nginx.service"})
        self.assertEqual(final["result"]["status"], "proposed")
        self.assertEqual(len(self.store.list_proposals("run_1__i-0abc")), 1)

    def test_proposal_failing_validation_degrades_to_no_action(self):
        from llm.llm_engine import LLMEngine
        self.patcher.set(LLMEngine, "analyze", lambda self, prompt: json.dumps({
            "action": "restart_service", "params": {"service_name": "sshd.service"},
            "reason": "restart sshd",
        }))
        result = self.manager.start_propose("run_1__i-0abc")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "COMPLETED")
        self.assertIsNone(final["result"]["action"])

    def test_malformed_gemini_response_degrades_to_no_action(self):
        from llm.llm_engine import LLMEngine
        self.patcher.set(LLMEngine, "analyze", lambda self, prompt: "not json")
        result = self.manager.start_propose("run_1__i-0abc")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "COMPLETED")
        self.assertIsNone(final["result"]["action"])

    def test_propose_passes_prior_history_to_prompt_builder(self):
        # Repeat-action awareness: propose() must read this
        # investigation's own prior proposals BEFORE building the new
        # prompt, so Gemini can see what was already tried.
        self.store.append_proposal(
            "run_1__i-0abc", "p-0", "run_1", "i-0abc", "EC2",
            "clear_disk_space", {"recipe": "vacuum_journal"}, "disk was full",
        )

        seen_history = {}

        class _CapturingBuilder:
            def build_prompt(self, report, resource_type, *, running_services=None, asg_bounds=None, history=None):
                seen_history["history"] = history
                return "prompt"

        self.patcher.set(rm, "RemediationPromptBuilder", _CapturingBuilder)

        result = self.manager.start_propose("run_1__i-0abc")
        _wait_for_terminal(self.manager, result["job_id"])

        self.assertEqual(len(seen_history["history"]), 1)
        self.assertEqual(seen_history["history"][0]["action"], "clear_disk_space")

    def test_asg_resource_type_proposes_scale_asg(self):
        self.patcher.set(rm, "_read_json", lambda p: _report() if "reports" in str(p) else _asg_context())
        from llm.llm_engine import LLMEngine
        self.patcher.set(LLMEngine, "analyze", lambda self, prompt: json.dumps({
            "action": "scale_asg", "params": {"desired_capacity": 3},
            "reason": "insufficient capacity",
        }))
        result = self.manager.start_propose("run_1__asg-1")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["result"]["action"], "scale_asg")
        self.assertEqual(final["result"]["params"], {"desired_capacity": 3})

    def test_no_report_surfaces_as_failed_404(self):
        self.patcher.set(rm.Path, "exists", lambda self: False)
        result = self.manager.start_propose("run_1__i-0abc")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "FAILED")
        self.assertEqual(final["error_status"], 404)

    def test_unsupported_resource_type_surfaces_as_failed_400(self):
        self.patcher.set(
            rm, "_read_json",
            lambda p: _report() if "reports" in str(p) else {"resource_type": "Load Balancer"},
        )
        result = self.manager.start_propose("run_1__i-0abc")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "FAILED")
        self.assertEqual(final["error_status"], 400)

    def test_gemini_failure_surfaces_as_failed_503(self):
        from llm.llm_engine import LLMEngine

        def _boom(self, prompt):
            raise RuntimeError("gemini exploded")

        self.patcher.set(LLMEngine, "analyze", _boom)
        result = self.manager.start_propose("run_1__i-0abc")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "FAILED")
        self.assertEqual(final["error_status"], 503)

    def test_get_job_status_unknown_job_id_returns_none(self):
        self.assertIsNone(self.manager.get_job_status("does-not-exist"))


class TestRemediationManagerApproveAndExecute(unittest.TestCase):

    def setUp(self):
        self.manager = RemediationManager()
        self.store = _InMemoryStore()

        self.patcher = _Patcher()
        self.patcher.set(rm, "remediation_store", self.store)
        self.patcher.set(rm.remediation_collector, "discover_running_services", lambda instance_id: ["nginx.service"])
        self.patcher.set(rm.remediation_collector, "get_asg_bounds", lambda asg_name: (1, 5))
        self.patcher.set(
            rm.remediation_collector, "restart_service",
            lambda instance_id, service_name: {"status": "Success", "stdout": "", "stderr": "", "exit_code": 0},
        )
        self.patcher.set(rm.remediation_collector, "reboot_instance", lambda instance_id: None)
        self.patcher.set(rm.remediation_collector, "set_asg_desired_capacity", lambda asg_name, capacity: None)
        self.patcher.set(
            rm.remediation_collector, "clear_disk_space",
            lambda instance_id, recipe_command: {"status": "Success", "stdout": "", "stderr": "", "exit_code": 0},
        )

        self.store.append_proposal(
            "run_1__i-0abc", "p-1", "run_1", "i-0abc", "EC2",
            "restart_service", {"service_name": "nginx.service"}, "nginx is failing",
        )

    def tearDown(self):
        self.patcher.restore()

    def test_approve_executes_and_marks_executed(self):
        result = self.manager.approve_and_execute("run_1__i-0abc", "p-1")
        self.assertEqual(result["status"], "executed")
        self.assertEqual(result["execution_result"]["status"], "Success")

    def test_approve_unknown_proposal_raises_not_found(self):
        with self.assertRaises(rm.RemediationNotFoundError):
            self.manager.approve_and_execute("run_1__i-0abc", "does-not-exist")

    def test_approve_already_executed_proposal_raises_invalid_state(self):
        self.manager.approve_and_execute("run_1__i-0abc", "p-1")
        with self.assertRaises(rm.RemediationInvalidStateError):
            self.manager.approve_and_execute("run_1__i-0abc", "p-1")

    def test_approve_revalidates_and_fails_if_service_no_longer_running(self):
        self.patcher.set(rm.remediation_collector, "discover_running_services", lambda instance_id: ["other.service"])
        with self.assertRaises(rm.RemediationExecutionFailedError):
            self.manager.approve_and_execute("run_1__i-0abc", "p-1")
        updated = self.store.get_proposal("run_1__i-0abc", "p-1")
        self.assertEqual(updated["status"], "execution_failed")

    def test_approve_aws_failure_marks_execution_failed(self):
        def _boom(instance_id, service_name):
            raise RemediationExecutionError("send_command failed: AccessDenied")

        self.patcher.set(rm.remediation_collector, "restart_service", _boom)
        with self.assertRaises(rm.RemediationExecutionFailedError):
            self.manager.approve_and_execute("run_1__i-0abc", "p-1")
        updated = self.store.get_proposal("run_1__i-0abc", "p-1")
        self.assertEqual(updated["status"], "execution_failed")

    def test_start_approve_and_execute_async_completes(self):
        result = self.manager.start_approve_and_execute("run_1__i-0abc", "p-1")
        final = _wait_for_terminal(self.manager, result["job_id"])
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["result"]["status"], "executed")


class TestRemediationManagerReject(unittest.TestCase):

    def setUp(self):
        self.manager = RemediationManager()
        self.store = _InMemoryStore()
        self.patcher = _Patcher()
        self.patcher.set(rm, "remediation_store", self.store)
        self.store.append_proposal(
            "run_1__i-0abc", "p-1", "run_1", "i-0abc", "EC2",
            "restart_service", {"service_name": "nginx.service"}, "nginx is failing",
        )

    def tearDown(self):
        self.patcher.restore()

    def test_reject_marks_rejected(self):
        result = self.manager.reject("run_1__i-0abc", "p-1")
        self.assertEqual(result["status"], "rejected")

    def test_reject_unknown_proposal_raises_not_found(self):
        with self.assertRaises(rm.RemediationNotFoundError):
            self.manager.reject("run_1__i-0abc", "does-not-exist")

    def test_reject_already_decided_proposal_raises_invalid_state(self):
        self.manager.reject("run_1__i-0abc", "p-1")
        with self.assertRaises(rm.RemediationInvalidStateError):
            self.manager.reject("run_1__i-0abc", "p-1")


if __name__ == "__main__":
    unittest.main()
