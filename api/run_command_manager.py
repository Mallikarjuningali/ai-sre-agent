"""
=========================================================
AI SRE AGENT
Module : Run Command Manager
Purpose:
    Backs a deliberately separate, human-only admin tool: run ANY shell
    command on a chosen EC2 instance via AWS Systems Manager Run
    Command, straight from the dashboard - no Gemini involvement, no
    fixed action menu, unlike the Remediation actions feature
    (api/remediation_manager.py). This is the one place in this
    codebase that executes genuinely free-form, human-typed text on
    real AWS infrastructure.

    The only safety rails are: (1) instance_id must be a currently
    discoverable EC2 instance - re-validated against live AWS resource
    discovery on every call, never trusted as-is, same as every other
    AWS-mutating feature in this codebase; (2) every attempt and its
    outcome is recorded to an append-only audit trail
    (utils/run_command_store.py), win or lose. The command text itself
    is never validated, restricted, or allowlisted - the human who
    typed it, and the explicit confirmation step the dashboard requires
    before calling this, are this feature's entire security boundary.
=========================================================
"""
from __future__ import annotations

from typing import Any, Dict

from api.resource_discovery import EC2_LABEL, discover_resources
from collector.remediation import RemediationExecutionError, get_command_result, send_ssm_command
from utils import run_command_store
from utils.logger import get_logger

logger = get_logger(__name__)


class RunCommandUnknownInstanceError(Exception):
    """instance_id is not a currently discoverable EC2 instance."""


class RunCommandInvalidRequestError(Exception):
    """command is empty/blank."""


class RunCommandExecutionError(Exception):
    """AWS itself could not tell us an outcome for this command (SendCommand
    failed outright, or the poll for a result timed out) - wraps
    collector.remediation.RemediationExecutionError under this feature's
    own exception type so api/app.py doesn't need to import collector
    internals directly. A command that DID run and reached a terminal
    status - including a non-zero exit code - is returned normally by
    run_command(), never raised here; that is real, informative
    evidence for the audit trail, not an ambiguous non-result."""


def _validate_instance(instance_id: str) -> None:
    resources = discover_resources()
    known_ids = {r["id"] for r in resources.get(EC2_LABEL, [])}
    if instance_id not in known_ids:
        raise RunCommandUnknownInstanceError(
            f"{instance_id} is not a currently discoverable EC2 instance."
        )


def run_command(instance_id: str, command: str) -> Dict[str, Any]:
    """Validates instance_id, runs command on it via SSM Run Command,
    records the attempt and its outcome to the audit trail either way,
    and returns the result ({"status", "stdout", "stderr", "exit_code"})."""

    _validate_instance(instance_id)

    if not command or not command.strip():
        raise RunCommandInvalidRequestError("command must not be empty.")

    try:
        command_id = send_ssm_command(instance_id, command, comment="ai-sre-agent ad-hoc run-command")
        result = get_command_result(command_id, instance_id)
    except RemediationExecutionError as exc:
        run_command_store.append_record(instance_id, command, status="error", error=str(exc))
        logger.error(f"run_command failed for instance {instance_id}: {exc}")
        raise RunCommandExecutionError(str(exc)) from exc

    run_command_store.append_record(instance_id, command, status=result["status"], result=result)
    return result
