"""
Streamlit AppTest smoke test for the Single Resource Investigation
custom time-window picker added to
dashboard/components/investigation_launcher.py (Single Resource
Investigation only - Full Investigation is untouched by this feature).

Same technique as tests/cost_explorer/test_dashboard_ui_smoke.py: calls
the real render function with a stub `services` namespace, and drives
the actual Streamlit widgets (checkbox/date_input/time_input/button)
through AppTest rather than asserting on internal helper functions, so
this would catch a real widget-key mismatch or render crash.

Only runs where streamlit.testing.v1.AppTest is importable (the
dashboard/.venv, not the root project .venv - see that smoke test's own
skip condition for why).
"""
import unittest
from datetime import date, time
from pathlib import Path

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path + datetime.UTC shim

try:
    from streamlit.testing.v1 import AppTest
    _APPTEST_AVAILABLE = True
except Exception:  # pragma: no cover - depends on installed streamlit version
    # Broader than ImportError on purpose: the root project .venv's streamlit
    # install fails to import (starlette version mismatch - see
    # tests/cost_explorer/test_dashboard_ui_smoke.py's own skip condition),
    # but only cleanly as ImportError the FIRST time anything in the test
    # process attempts it. streamlit/__init__.py partially runs before that
    # failure, leaving some of its submodules (e.g.
    # delta_generator_singletons) fully imported and cached in sys.modules;
    # a second, unrelated test file's import attempt later in the same
    # pytest run reuses that cache and raises RuntimeError
    # ("DeltaGeneratorSingleton instance already exists!") instead - not
    # an ImportError, but just as unavailable.
    _APPTEST_AVAILABLE = False

_REPO_ROOT = Path(__file__).resolve().parents[2]

_SCRIPT = '''
import sys
sys.path.insert(0, "__REPO_ROOT__")
sys.path.insert(0, "__DASHBOARD_ROOT__")

from types import SimpleNamespace

import streamlit as st

from components import investigation_launcher


class _StubSummaryService:
    def get_overview(self):
        return {"kpis": {}, "latest_execution": {}}


class _StubCollectorService:
    def get_collector_health(self):
        return {}


class _StubResourceService:
    def get_inventory(self):
        return {"EC2 Instance": [{"id": "i-1", "label": "web-1"}]}


class _StubInvestigationService:
    is_live = True

    def start_full_investigation(self):
        return {"run_id": "full-1", "status": "QUEUED", "started_at": "2026-01-15T10:00:00+05:30"}

    def start_resource_investigation(self, resource_type, resource_id, start_time=None, end_time=None):
        # Exposed via session_state so the driving test (outside this
        # script's own exec namespace) can see what was actually passed.
        st.session_state["_test_captured_call"] = (resource_type, resource_id, start_time, end_time)
        return {"run_id": "res-1", "status": "QUEUED", "started_at": "2026-01-15T10:00:00+05:30"}

    def get_run_status(self, run_id):
        return None


services = SimpleNamespace(
    summary=_StubSummaryService(),
    collector=_StubCollectorService(),
    resource=_StubResourceService(),
    investigation=_StubInvestigationService(),
)
config = SimpleNamespace()

investigation_launcher.render_launcher(services, config)
'''.replace("__REPO_ROOT__", str(_REPO_ROOT)).replace("__DASHBOARD_ROOT__", str(_REPO_ROOT / "dashboard"))


@unittest.skipUnless(_APPTEST_AVAILABLE, "streamlit.testing.v1.AppTest not available in this environment")
class TestInvestigationLauncherTimeWindowPicker(unittest.TestCase):

    def test_renders_without_exceptions_and_window_collapsed_by_default(self):
        at = AppTest.from_string(_SCRIPT, default_timeout=15)
        at.run()
        self.assertFalse(at.exception)
        self.assertFalse(at.checkbox(key="launch_use_custom_window").value)

    def test_invalid_window_disables_start_button(self):
        at = AppTest.from_string(_SCRIPT, default_timeout=15)
        at.run()

        at.checkbox(key="launch_use_custom_window").set_value(True).run()
        self.assertFalse(at.exception)

        at.date_input(key="launch_window_start_date").set_value(date(2026, 1, 15)).run()
        at.time_input(key="launch_window_start_time").set_value(time(10, 0)).run()
        at.date_input(key="launch_window_end_date").set_value(date(2026, 1, 15)).run()
        at.time_input(key="launch_window_end_time").set_value(time(9, 0)).run()  # before start -> invalid

        self.assertFalse(at.exception)
        self.assertTrue(at.button(key="launch_start_resource").value is False)
        start_button = next(b for b in at.button if b.key == "launch_start_resource")
        self.assertTrue(start_button.disabled)

    def test_valid_window_forwards_start_and_end_time_to_service(self):
        at = AppTest.from_string(_SCRIPT, default_timeout=15)
        at.run()

        at.checkbox(key="launch_use_custom_window").set_value(True).run()
        at.date_input(key="launch_window_start_date").set_value(date(2026, 1, 15)).run()
        at.time_input(key="launch_window_start_time").set_value(time(9, 0)).run()
        at.date_input(key="launch_window_end_date").set_value(date(2026, 1, 15)).run()
        at.time_input(key="launch_window_end_time").set_value(time(10, 0)).run()  # after start -> valid

        self.assertFalse(at.exception)
        start_button = next(b for b in at.button if b.key == "launch_start_resource")
        self.assertFalse(start_button.disabled)

        at.button(key="launch_start_resource").click().run()
        self.assertFalse(at.exception)

        resource_type, resource_id, start_time, end_time = at.session_state["_test_captured_call"]
        self.assertEqual((resource_type, resource_id), ("EC2 Instance", "i-1"))
        self.assertIsNotNone(start_time)
        self.assertIsNotNone(end_time)
        self.assertLess(start_time, end_time)


if __name__ == "__main__":
    unittest.main()
