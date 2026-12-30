"""
Tests for api/run_command_manager.py - the free-form, human-only Run
Command admin tool. Every AWS-facing call and the audit-trail store are
stubbed; this file never touches AWS or disk.
"""
import unittest

import api.run_command_manager as rcm
from api.run_command_manager import (
    RunCommandExecutionError,
    RunCommandInvalidRequestError,
    RunCommandUnknownInstanceError,
    run_command,
)
from collector.remediation import RemediationExecutionError


class _FakeStore:
    def __init__(self):
        self.records = []

    def append_record(self, instance_id, command, status, result=None, error=None):
        record = {
            "instance_id": instance_id, "command": command,
            "status": status, "result": result, "error": error,
        }
        self.records.append(record)
        return record


class _Patcher:
    def __init__(self):
        self._originals = []

    def set(self, obj, name, value):
        self._originals.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def restore(self):
        for obj, name, original in reversed(self._originals):
            setattr(obj, name, original)


class RunCommandManagerTests(unittest.TestCase):
    def setUp(self):
        self.patcher = _Patcher()
        self.store = _FakeStore()
        self.patcher.set(rcm, "discover_resources", lambda: {"EC2 Instance": [{"id": "i-0abc", "label": "web-1"}]})
        self.patcher.set(rcm, "run_command_store", self.store)

    def tearDown(self):
        self.patcher.restore()

    def test_unknown_instance_rejected_before_any_aws_call(self):
        called = []
        self.patcher.set(rcm, "send_ssm_command", lambda *a, **k: called.append(1) or "cmd-1")

        with self.assertRaises(RunCommandUnknownInstanceError):
            run_command("i-not-real", "uptime")

        self.assertEqual(called, [])
        self.assertEqual(self.store.records, [])

    def test_blank_command_rejected(self):
        with self.assertRaises(RunCommandInvalidRequestError):
            run_command("i-0abc", "   ")

    def test_successful_command_returns_result_and_is_audited(self):
        self.patcher.set(rcm, "send_ssm_command", lambda instance_id, command, comment=None: "cmd-1")
        self.patcher.set(
            rcm, "get_command_result",
            lambda command_id, instance_id, poll_timeout=None, poll_interval=None: {
                "status": "Success", "stdout": "ok\n", "stderr": "", "exit_code": 0,
            },
        )

        result = run_command("i-0abc", "uptime")

        self.assertEqual(result["status"], "Success")
        self.assertEqual(len(self.store.records), 1)
        self.assertEqual(self.store.records[0]["command"], "uptime")
        self.assertEqual(self.store.records[0]["status"], "Success")

    def test_failed_command_status_is_returned_not_raised(self):
        """A command that ran and failed (non-zero exit) is real,
        informative evidence - returned normally, not an exception."""
        self.patcher.set(rcm, "send_ssm_command", lambda instance_id, command, comment=None: "cmd-1")
        self.patcher.set(
            rcm, "get_command_result",
            lambda command_id, instance_id, poll_timeout=None, poll_interval=None: {
                "status": "Failed", "stdout": "", "stderr": "no such file", "exit_code": 1,
            },
        )

        result = run_command("i-0abc", "cat /nope")

        self.assertEqual(result["status"], "Failed")
        self.assertEqual(self.store.records[0]["status"], "Failed")

    def test_aws_level_failure_raises_and_is_audited(self):
        self.patcher.set(
            rcm, "send_ssm_command",
            lambda instance_id, command, comment=None: (_ for _ in ()).throw(RemediationExecutionError("boom")),
        )

        with self.assertRaises(RunCommandExecutionError):
            run_command("i-0abc", "uptime")

        self.assertEqual(len(self.store.records), 1)
        self.assertEqual(self.store.records[0]["status"], "error")
        self.assertIn("boom", self.store.records[0]["error"])


if __name__ == "__main__":
    unittest.main()
