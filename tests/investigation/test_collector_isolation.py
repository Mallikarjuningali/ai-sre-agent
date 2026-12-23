"""
Tests for api/investigation_manager.py::InvestigationManager.
_run_collector_isolated() (issue #9, part 3).

Before this fix, _execute_full()/_execute_resource() called all four
collectors' main() functions inside one shared try/except with
Analyzer.run_all()/run(). A single collector's AWS failure (bad
permissions, throttling, a transient API error) raised an exception
that propagated straight past the remaining collectors AND the
Analyzer call, aborting the entire investigation - even when the other
collectors, and Analyzer, would have been fine.

Fix: each collector call is now wrapped individually via
_run_collector_isolated(), which catches, logs, and returns a bool
instead of letting the exception propagate.
"""
import sys
import unittest
from unittest.mock import MagicMock, patch

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path + datetime.UTC shim

# See test_run_id_uniqueness.py for why this module is imported directly,
# once, at module level, rather than relying on whatever another test
# file's sys.modules stub left behind - a fresh `import ... as im_mod`
# inside setUp() would re-resolve "api.investigation_manager" through
# sys.modules at that later point in time, which may by then have been
# overwritten by another test file's collection-time stub, even though
# this very import captured the real module first.
sys.modules.pop("api.investigation_manager", None)
import api.investigation_manager as _im_mod  # noqa: E402
from api.investigation_manager import InvestigationManager  # noqa: E402


class TestRunCollectorIsolated(unittest.TestCase):

    def test_successful_collector_returns_true(self):
        collector_main = MagicMock()

        result = InvestigationManager._run_collector_isolated("alb", collector_main)

        self.assertTrue(result)
        collector_main.assert_called_once()

    def test_failing_collector_returns_false_instead_of_raising(self):
        collector_main = MagicMock(side_effect=Exception("AccessDenied"))

        result = InvestigationManager._run_collector_isolated("alb", collector_main)

        self.assertFalse(result)


class TestExecuteFullContinuesPastOneFailedCollector(unittest.TestCase):
    """_execute_full()'s four collector calls must all still be attempted,
    and Analyzer.run_all() must still run, even when one collector
    raises - this is the actual regression the issue describes, not just
    the helper's own isolated behavior."""

    def setUp(self):
        im_mod = _im_mod
        self.im_mod = im_mod

        self.manager = InvestigationManager()

        self._patches = []
        for attr in ("cloudwatch_collector", "alb_collector", "autoscaling_collector", "cloudtrail_collector"):
            mock_collector = MagicMock()
            p = patch.object(im_mod, attr, mock_collector)
            p.start()
            self._patches.append(p)
            setattr(self, attr, mock_collector)

        self.analyzer_patch = patch.object(im_mod, "Analyzer")
        self.mock_analyzer_cls = self.analyzer_patch.start()
        self._patches.append(self.analyzer_patch)

        # _execute_full() now builds one shared AlarmLookup per run
        # (issue #10) before the collector loop even starts - without
        # mocking this too, this test would make a real describe_alarms()
        # AWS call (AlarmLookup._load() swallows any failure internally,
        # so it wouldn't fail the test, but it's still a live call this
        # suite should never make).
        self.alarm_lookup_patch = patch.object(
            InvestigationManager, "_shared_alarm_lookup", return_value=MagicMock()
        )
        self.alarm_lookup_patch.start()
        self._patches.append(self.alarm_lookup_patch)

        # alb collector fails; the others must still run.
        self.alb_collector.main.side_effect = Exception("ALB permissions denied")

    def tearDown(self):
        for p in self._patches:
            p.stop()

    def test_other_collectors_and_analyzer_still_run_after_one_fails(self):
        run_id = self.manager._claim_run_id()

        self.manager._execute_full(run_id)

        self.cloudwatch_collector.main.assert_called_once()
        self.alb_collector.main.assert_called_once()
        self.autoscaling_collector.main.assert_called_once()
        self.cloudtrail_collector.main.assert_called_once()
        self.mock_analyzer_cls.return_value.run_all.assert_called_once()

        # The run must still finish - a failed collector is not the same
        # as a failed investigation.
        status = self.manager.get_status(run_id)
        self.assertEqual(status["status"], "COMPLETED")


class TestSharedAlarmLookup(unittest.TestCase):
    """Tests for issue #10, part 2: cloudwatch.py/alb.py/autoscaling.py
    each used to build their own AlarmLookup (one describe_alarms() call
    each), fetching the same account-wide alarm list 3 times per run
    despite each one's own docstring claiming "once per run" (true only
    in isolation). Fix: InvestigationManager._execute_full()/
    _execute_resource() now build exactly one AlarmLookup per
    investigation run and pass the SAME instance to all three."""

    def setUp(self):
        self.manager = InvestigationManager()

        self._patches = []
        for attr in ("cloudwatch_collector", "alb_collector", "autoscaling_collector", "cloudtrail_collector"):
            mock_collector = MagicMock()
            p = patch.object(_im_mod, attr, mock_collector)
            p.start()
            self._patches.append(p)
            setattr(self, attr, mock_collector)

        self.analyzer_patch = patch.object(_im_mod, "Analyzer")
        self.mock_analyzer_cls = self.analyzer_patch.start()
        self._patches.append(self.analyzer_patch)

        self.get_cw_client_patch = patch.object(_im_mod, "get_cloudwatch_client", return_value=MagicMock())
        self.get_cw_client_patch.start()
        self._patches.append(self.get_cw_client_patch)

        self.alarm_lookup_cls_patch = patch.object(_im_mod, "AlarmLookup")
        self.mock_alarm_lookup_cls = self.alarm_lookup_cls_patch.start()
        self._patches.append(self.alarm_lookup_cls_patch)

        # _execute_resource() also writes a real ExecutionSummary and
        # calls the real dashboard export - mocked here purely to keep
        # this test to in-memory calls, not a reason this test exists.
        self.summary_patch = patch.object(_im_mod, "ExecutionSummary")
        self.summary_patch.start()
        self._patches.append(self.summary_patch)

        self.export_patch = patch.object(_im_mod, "export_dashboard_feed")
        self.export_patch.start()
        self._patches.append(self.export_patch)

    def tearDown(self):
        for p in self._patches:
            p.stop()

    def test_full_investigation_builds_alarm_lookup_once_and_shares_it(self):
        run_id = self.manager._claim_run_id()

        self.manager._execute_full(run_id)

        self.mock_alarm_lookup_cls.assert_called_once()

        shared_instance = self.mock_alarm_lookup_cls.return_value
        self.assertEqual(self.cloudwatch_collector.main.call_args.kwargs["alarm_lookup"], shared_instance)
        self.assertEqual(self.alb_collector.main.call_args.kwargs["alarm_lookup"], shared_instance)
        self.assertEqual(self.autoscaling_collector.main.call_args.kwargs["alarm_lookup"], shared_instance)

    def test_resource_investigation_builds_alarm_lookup_once_and_shares_it(self):
        run_id = self.manager._claim_run_id(resource_type="EC2", resource_id="i-0abc")

        self.manager._execute_resource(run_id, "i-0abc")

        self.mock_alarm_lookup_cls.assert_called_once()

        shared_instance = self.mock_alarm_lookup_cls.return_value
        self.assertEqual(self.cloudwatch_collector.main.call_args.kwargs["alarm_lookup"], shared_instance)
        self.assertEqual(self.alb_collector.main.call_args.kwargs["alarm_lookup"], shared_instance)
        self.assertEqual(self.autoscaling_collector.main.call_args.kwargs["alarm_lookup"], shared_instance)

        # cloudtrail never took an alarm_lookup to begin with - unaffected.
        self.assertNotIn("alarm_lookup", self.cloudtrail_collector.main.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
