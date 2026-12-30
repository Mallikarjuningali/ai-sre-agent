"""
=========================================================
AI SRE AGENT
Module : Remediation Actions (allowlist + validator)
Purpose:
    The security boundary for the Gemini-generated remediation proposal
    used by the optional Remediation actions feature (see
    api/remediation_manager.py). Gemini is NEVER allowed to write a
    command, a path, or anything that reaches AWS directly - it only
    ever proposes:
      - WHICH of exactly 4 fixed action types to run (or none), and
      - a FEW already-constrained parameters for that type.

    Every parameter is validated here against facts this code already
    discovered independently (the services genuinely running on the
    target instance, the ASG's own Min/MaxSize, a hardcoded enum of disk
    cleanup recipes) - never against anything Gemini itself supplied as
    "context." A proposal that fails validation (for any reason,
    including Gemini returning something malformed or evasive) is never
    executed - api/remediation_manager.py must reject it outright, the
    same way a failed Logs Insights filter proposal
    (utils/log_insights_query.py) falls back rather than running an
    unvalidated string against AWS.

    validate_action() is called TWICE for every remediation that
    actually executes: once at propose time (informational - shows the
    human what would run), and again at approve_and_execute time
    (defense in depth against a stale or tampered proposal id - the
    re-validation re-reads the live facts, e.g. the ASG's current
    Min/MaxSize, rather than trusting whatever was true at propose
    time).
=========================================================
"""

from typing import Dict, List, Optional

RESTART_SERVICE = "restart_service"
REBOOT_INSTANCE = "reboot_instance"
SCALE_ASG = "scale_asg"
CLEAR_DISK_SPACE = "clear_disk_space"

ACTION_TYPES = (RESTART_SERVICE, REBOOT_INSTANCE, SCALE_ASG, CLEAR_DISK_SPACE)

# Fixed, hardcoded command strings - Gemini only ever names WHICH recipe,
# never supplies any path or command text itself.
DISK_CLEANUP_RECIPES = {
    "vacuum_journal": "sudo journalctl --vacuum-size=200M",
    "clear_tmp_old": "sudo find /tmp -type f -mtime +7 -delete",
}


class RemediationValidationError(Exception):
    """A proposed remediation action failed validation - caller must
    reject the proposal outright, never execute it."""


def _validate_restart_service(params: Dict, *, running_services: Optional[List[str]]) -> Dict:
    if running_services is None:
        raise RemediationValidationError(
            "restart_service requires the list of actually-running services to validate against."
        )

    service_name = params.get("service_name")
    if not isinstance(service_name, str) or not service_name.strip():
        raise RemediationValidationError("restart_service requires a non-empty 'service_name' string.")

    service_name = service_name.strip()
    if service_name not in running_services:
        raise RemediationValidationError(
            f"{service_name!r} is not among the services discovered as running on this instance."
        )

    return {"service_name": service_name}


def _validate_reboot_instance(params: Dict) -> Dict:
    if params:
        raise RemediationValidationError("reboot_instance takes no parameters.")
    return {}


def _validate_scale_asg(params: Dict, *, asg_min: Optional[int], asg_max: Optional[int]) -> Dict:
    if asg_min is None or asg_max is None:
        raise RemediationValidationError(
            "scale_asg requires the target ASG's own MinSize/MaxSize to validate against."
        )

    desired_capacity = params.get("desired_capacity")
    if not isinstance(desired_capacity, int) or isinstance(desired_capacity, bool):
        raise RemediationValidationError("scale_asg requires an integer 'desired_capacity'.")

    if desired_capacity < asg_min or desired_capacity > asg_max:
        raise RemediationValidationError(
            f"desired_capacity {desired_capacity} is outside this ASG's own bounds "
            f"({asg_min}-{asg_max})."
        )

    return {"desired_capacity": desired_capacity}


def _validate_clear_disk_space(params: Dict) -> Dict:
    recipe = params.get("recipe")
    if not isinstance(recipe, str) or recipe not in DISK_CLEANUP_RECIPES:
        raise RemediationValidationError(f"'recipe' must be one of {sorted(DISK_CLEANUP_RECIPES)}.")
    return {"recipe": recipe}


def validate_action(
    action: Optional[str],
    params: Optional[Dict],
    *,
    running_services: Optional[List[str]] = None,
    asg_min: Optional[int] = None,
    asg_max: Optional[int] = None,
) -> Dict:
    """Validates a proposed {action, params} pair against the fixed
    allowlist above. Returns {"action": ..., "params": {...}} with
    params normalized to exactly the validated shape - never passes
    through any extra key params may have contained. Raises
    RemediationValidationError on anything that doesn't validate
    cleanly; never "repairs" a proposal."""

    if action not in ACTION_TYPES:
        raise RemediationValidationError(f"action must be one of {ACTION_TYPES}, got {action!r}.")

    params = params or {}
    if not isinstance(params, dict):
        raise RemediationValidationError("params must be an object.")

    if action == RESTART_SERVICE:
        validated_params = _validate_restart_service(params, running_services=running_services)
    elif action == REBOOT_INSTANCE:
        validated_params = _validate_reboot_instance(params)
    elif action == SCALE_ASG:
        validated_params = _validate_scale_asg(params, asg_min=asg_min, asg_max=asg_max)
    else:
        validated_params = _validate_clear_disk_space(params)

    return {"action": action, "params": validated_params}
