"""
Tests for utils/logger.py (issue #13 - previously an unbounded
logging.FileHandler with a hardcoded Asia/Kolkata timezone). Uses
unique logger names per test and closes/removes handlers afterward so
tests never leak file handles or interfere with each other via
logging.getLogger()'s global name registry.
"""
import importlib
import logging
import logging.handlers
import os
import unittest

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

from utils.logger import get_logger
import config.settings as settings_mod


class TestGetLoggerRotation(unittest.TestCase):

    def tearDown(self):
        logger = logging.getLogger("TestRotationLogger")
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)

    def test_file_handler_is_rotating_with_configured_limits(self):
        logger = get_logger("TestRotationLogger")

        rotating_handlers = [
            h for h in logger.handlers
            if isinstance(h, logging.handlers.RotatingFileHandler)
        ]

        self.assertEqual(len(rotating_handlers), 1)
        handler = rotating_handlers[0]
        self.assertEqual(handler.maxBytes, settings_mod.LOG_MAX_BYTES)
        self.assertEqual(handler.backupCount, settings_mod.LOG_BACKUP_COUNT)

    def test_second_call_with_same_name_reuses_existing_handlers(self):
        first = get_logger("TestRotationLogger")
        second = get_logger("TestRotationLogger")

        self.assertIs(first, second)
        self.assertEqual(len(first.handlers), 2)  # file + console, not doubled

    def test_logger_does_not_propagate_to_root(self):
        logger = get_logger("TestRotationLogger")

        self.assertFalse(logger.propagate)


class TestLogTimezone(unittest.TestCase):

    def test_invalid_timezone_falls_back_to_utc_without_raising(self):
        os.environ["LOG_TIMEZONE"] = "Not/AReal/Zone"
        try:
            importlib.reload(settings_mod)
            import utils.logger as logger_mod
            importlib.reload(logger_mod)
            self.assertEqual(str(logger_mod._tz), "UTC")
        finally:
            del os.environ["LOG_TIMEZONE"]
            importlib.reload(settings_mod)
            import utils.logger as logger_mod
            importlib.reload(logger_mod)

    def test_valid_timezone_override_is_used(self):
        os.environ["LOG_TIMEZONE"] = "America/New_York"
        try:
            importlib.reload(settings_mod)
            import utils.logger as logger_mod
            importlib.reload(logger_mod)
            self.assertEqual(str(logger_mod._tz), "America/New_York")
        finally:
            del os.environ["LOG_TIMEZONE"]
            importlib.reload(settings_mod)
            import utils.logger as logger_mod
            importlib.reload(logger_mod)

    def test_default_timezone_is_kolkata(self):
        os.environ.pop("LOG_TIMEZONE", None)
        importlib.reload(settings_mod)
        import utils.logger as logger_mod
        importlib.reload(logger_mod)
        self.assertEqual(str(logger_mod._tz), "Asia/Kolkata")


if __name__ == "__main__":
    unittest.main()
