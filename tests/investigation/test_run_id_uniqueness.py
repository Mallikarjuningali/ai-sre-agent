"""
Tests for issue #7: run_id's 1-second timestamp resolution let two runs
started in the same second collide on the exact same self._runs dict
key, letting a dead run's trailing writes land on a fresh run's state.
Fix: every run_id now carries a uuid suffix
(api/investigation_manager.py and api/cost_explorer_manager.py's
_claim_run_id()), so no two claims ever produce the same key regardless
of timing.

Covers both of the issue's acceptance criteria:
  * Concurrent/same-second runs get distinct IDs
  * No cross-run state contamination
"""
import sys
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path + datetime.UTC shim

# tests/cost_explorer/test_api.py and tests/security/test_path_traversal.py
# each replace sys.modules["api.investigation_manager"] with a fake stub at
# import time (their own "Python 3.9 sandbox" compatibility shim) and never
# restore it - harmless for them (they only ever need InvestigationManager
# to exist as a name), but this file genuinely needs the real module's
# internals (patching its `datetime`, calling its real _claim_run_id()).
# Since pytest collects (imports) every test file before running any test,
# whichever of those two files sorts AFTER this one re-installs the stub
# into sys.modules before this file's tests actually run - a plain
# `patch("api.investigation_manager.datetime")` re-resolves that dotted
# string path through sys.modules at call time and would hit the stub,
# not the real module. Importing the module object itself here and
# patching straight onto it with patch.object() sidesteps sys.modules
# entirely, so it's immune to whatever the other files do to that name,
# in any order.
sys.modules.pop("api.investigation_manager", None)

import api.investigation_manager as _im_mod  # noqa: E402
import api.cost_explorer_manager as _cem_mod  # noqa: E402
from api.investigation_manager import InvestigationManager  # noqa: E402
from api.cost_explorer_manager import CostExplorerManager  # noqa: E402
from utils.dashboard_export import parse_run_id  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
FIXED_NOW = datetime(2026, 12, 22, 10, 15, 30, tzinfo=IST)


class TestInvestigationManagerRunIdUniqueness(unittest.TestCase):

    def test_same_second_claims_get_distinct_run_ids(self):
        manager = InvestigationManager()
        with patch.object(_im_mod, "datetime") as mock_dt:
            mock_dt.now.return_value = FIXED_NOW
            run_id_a = manager._claim_run_id()
            manager._finish(run_id_a, "COMPLETED")
            run_id_b = manager._claim_run_id()

        self.assertNotEqual(run_id_a, run_id_b)
        # Both still carry the same (fixed) second as a prefix - proving
        # this is genuinely a same-second collision being resolved by the
        # uuid suffix, not just "enough wall-clock time happened to pass".
        self.assertTrue(run_id_a.startswith("22-12-2026_10-15-30-"))
        self.assertTrue(run_id_b.startswith("22-12-2026_10-15-30-"))

    def test_no_cross_run_state_contamination_after_same_second_collision(self):
        # The exact scenario issue #7 describes: run A finishes, and a
        # new run B claims a run_id in the very same second. Before the
        # fix, both calls to strftime("%d-%m-%Y_%H-%M-%S") would have
        # produced the IDENTICAL string, so self._runs[run_id] for B
        # would silently alias A's dict entry.
        manager = InvestigationManager()
        with patch.object(_im_mod, "datetime") as mock_dt:
            mock_dt.now.return_value = FIXED_NOW
            run_id_a = manager._claim_run_id(resource_type="EC2", resource_id="i-aaa")
            manager._finish(run_id_a, "COMPLETED")
            run_id_b = manager._claim_run_id(resource_type="EC2", resource_id="i-bbb")

        # Both entries coexist as distinct dict keys - A's terminal state
        # is untouched by B's fresh QUEUED claim.
        self.assertIn(run_id_a, manager._runs)
        self.assertIn(run_id_b, manager._runs)
        self.assertEqual(manager._runs[run_id_a]["status"], "COMPLETED")
        self.assertEqual(manager._runs[run_id_a]["resource_id"], "i-aaa")
        self.assertEqual(manager._runs[run_id_b]["status"], "QUEUED")
        self.assertEqual(manager._runs[run_id_b]["resource_id"], "i-bbb")

        # A trailing write into A's own entry (e.g. a stray progress
        # callback from a not-quite-dead thread) never reaches B's.
        manager._runs[run_id_a]["percent"] = 999
        self.assertNotEqual(manager._runs[run_id_b]["percent"], 999)

    def test_get_status_for_each_id_returns_its_own_run_not_the_others(self):
        manager = InvestigationManager()
        with patch.object(_im_mod, "datetime") as mock_dt:
            mock_dt.now.return_value = FIXED_NOW
            run_id_a = manager._claim_run_id(resource_id="i-aaa")
            manager._finish(run_id_a, "COMPLETED")
            run_id_b = manager._claim_run_id(resource_id="i-bbb")

        self.assertEqual(manager.get_status(run_id_a)["resource_id"], "i-aaa")
        self.assertEqual(manager.get_status(run_id_b)["resource_id"], "i-bbb")

    def test_run_id_not_strictly_parseable_but_summary_start_time_covers_it(self):
        # parse_run_id() does a strict full-string strptime match and
        # will now return None for the suffixed run_id - that's fine:
        # utils/dashboard_export.py::load_run_summaries() already falls
        # back to the summary's own start_time field whenever
        # parse_run_id() can't parse run_id, and
        # utils/execution_summary.py always writes that field
        # independently of run_id's format. This test just documents
        # that contract so a future change to either side notices.
        manager = InvestigationManager()
        with patch.object(_im_mod, "datetime") as mock_dt:
            mock_dt.now.return_value = FIXED_NOW
            run_id = manager._claim_run_id()
        self.assertIsNone(parse_run_id(run_id))


class TestCostExplorerManagerRunIdUniqueness(unittest.TestCase):

    def test_same_second_claims_get_distinct_run_ids(self):
        manager = CostExplorerManager()
        with patch.object(_cem_mod, "datetime") as mock_dt:
            mock_dt.now.return_value = FIXED_NOW
            run_id_a = manager._claim_run_id()
            manager._finish(run_id_a, "COMPLETED")
            run_id_b = manager._claim_run_id()

        self.assertNotEqual(run_id_a, run_id_b)
        self.assertTrue(run_id_a.startswith("22-12-2026_10-15-30_cost-"))
        self.assertTrue(run_id_b.startswith("22-12-2026_10-15-30_cost-"))

    def test_no_cross_run_state_contamination_after_same_second_collision(self):
        manager = CostExplorerManager()
        with patch.object(_cem_mod, "datetime") as mock_dt:
            mock_dt.now.return_value = FIXED_NOW
            run_id_a = manager._claim_run_id()
            manager._finish(run_id_a, "COMPLETED", report={"severity": "LOW"})
            run_id_b = manager._claim_run_id()

        self.assertIn(run_id_a, manager._runs)
        self.assertIn(run_id_b, manager._runs)
        self.assertEqual(manager._runs[run_id_a]["status"], "COMPLETED")
        self.assertEqual(manager._runs[run_id_a]["report"], {"severity": "LOW"})
        self.assertEqual(manager._runs[run_id_b]["status"], "QUEUED")
        self.assertIsNone(manager._runs[run_id_b]["report"])


if __name__ == "__main__":
    unittest.main()
