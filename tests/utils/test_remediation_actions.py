"""
Tests for utils/remediation_actions.py - the security boundary for the
Gemini-generated remediation proposal used by the optional Remediation
actions feature. Gemini only ever names an action type plus a few
already-constrained parameters; everything here exists to make sure a
proposal that doesn't validate cleanly against the live facts
(running services, ASG bounds, the fixed disk-cleanup recipe enum) is
rejected outright, never "repaired" or partially accepted.
"""
import unittest

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path shim

from utils.remediation_actions import (
    ACTION_TYPES,
    CLEAR_DISK_SPACE,
    DISK_CLEANUP_RECIPES,
    REBOOT_INSTANCE,
    RESTART_SERVICE,
    SCALE_ASG,
    RemediationValidationError,
    validate_action,
)


class TestValidateActionRejectsUnknownAction(unittest.TestCase):

    def test_unknown_action_name_rejected(self):
        with self.assertRaises(RemediationValidationError):
            validate_action("delete_everything", {})

    def test_none_action_rejected(self):
        with self.assertRaises(RemediationValidationError):
            validate_action(None, {})

    def test_all_four_action_types_are_exactly_this_set(self):
        self.assertEqual(
            set(ACTION_TYPES),
            {RESTART_SERVICE, REBOOT_INSTANCE, SCALE_ASG, CLEAR_DISK_SPACE},
        )


class TestRestartService(unittest.TestCase):

    def test_accepts_a_genuinely_running_service(self):
        result = validate_action(
            RESTART_SERVICE,
            {"service_name": "nginx.service"},
            running_services=["nginx.service", "ai-sre-api.service"],
        )
        self.assertEqual(result, {"action": RESTART_SERVICE, "params": {"service_name": "nginx.service"}})

    def test_rejects_a_service_not_in_the_discovered_list(self):
        with self.assertRaises(RemediationValidationError):
            validate_action(
                RESTART_SERVICE,
                {"service_name": "sshd.service"},
                running_services=["nginx.service"],
            )

    def test_rejects_missing_running_services_context(self):
        with self.assertRaises(RemediationValidationError):
            validate_action(RESTART_SERVICE, {"service_name": "nginx.service"})

    def test_rejects_empty_service_name(self):
        with self.assertRaises(RemediationValidationError):
            validate_action(RESTART_SERVICE, {"service_name": "  "}, running_services=["nginx.service"])

    def test_rejects_non_string_service_name(self):
        with self.assertRaises(RemediationValidationError):
            validate_action(RESTART_SERVICE, {"service_name": 123}, running_services=["nginx.service"])


class TestRebootInstance(unittest.TestCase):

    def test_accepts_no_params(self):
        result = validate_action(REBOOT_INSTANCE, {})
        self.assertEqual(result, {"action": REBOOT_INSTANCE, "params": {}})

    def test_accepts_none_params(self):
        result = validate_action(REBOOT_INSTANCE, None)
        self.assertEqual(result, {"action": REBOOT_INSTANCE, "params": {}})

    def test_rejects_any_params(self):
        with self.assertRaises(RemediationValidationError):
            validate_action(REBOOT_INSTANCE, {"instance_id": "i-0abcdef"})


class TestScaleAsg(unittest.TestCase):

    def test_accepts_capacity_within_bounds(self):
        result = validate_action(
            SCALE_ASG, {"desired_capacity": 3}, asg_min=1, asg_max=5
        )
        self.assertEqual(result, {"action": SCALE_ASG, "params": {"desired_capacity": 3}})

    def test_rejects_capacity_above_max(self):
        with self.assertRaises(RemediationValidationError):
            validate_action(SCALE_ASG, {"desired_capacity": 99}, asg_min=1, asg_max=5)

    def test_rejects_capacity_below_min(self):
        with self.assertRaises(RemediationValidationError):
            validate_action(SCALE_ASG, {"desired_capacity": 0}, asg_min=1, asg_max=5)

    def test_rejects_missing_bounds_context(self):
        with self.assertRaises(RemediationValidationError):
            validate_action(SCALE_ASG, {"desired_capacity": 3})

    def test_rejects_non_integer_capacity(self):
        with self.assertRaises(RemediationValidationError):
            validate_action(SCALE_ASG, {"desired_capacity": "3"}, asg_min=1, asg_max=5)

    def test_rejects_bool_capacity(self):
        # bool is a subclass of int in Python - must be explicitly excluded.
        with self.assertRaises(RemediationValidationError):
            validate_action(SCALE_ASG, {"desired_capacity": True}, asg_min=0, asg_max=5)


class TestClearDiskSpace(unittest.TestCase):

    def test_accepts_a_known_recipe(self):
        recipe = next(iter(DISK_CLEANUP_RECIPES))
        result = validate_action(CLEAR_DISK_SPACE, {"recipe": recipe})
        self.assertEqual(result, {"action": CLEAR_DISK_SPACE, "params": {"recipe": recipe}})

    def test_rejects_an_unknown_recipe(self):
        with self.assertRaises(RemediationValidationError):
            validate_action(CLEAR_DISK_SPACE, {"recipe": "rm -rf /"})

    def test_rejects_a_recipe_that_is_not_a_string(self):
        with self.assertRaises(RemediationValidationError):
            validate_action(CLEAR_DISK_SPACE, {"recipe": 1})


if __name__ == "__main__":
    unittest.main()
