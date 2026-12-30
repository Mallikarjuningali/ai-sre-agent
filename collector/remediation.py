"""
=========================================================
AI SRE AGENT
Module : Remediation Collector (SSM / EC2 / ASG mutation calls)
Purpose:
    The module that actually mutates AWS state on behalf of the
    Remediation actions feature (api/remediation_manager.py). Every
    *remediation* caller passes send_ssm_command() only one of a few
    fixed, hardcoded command strings (DISCOVER_SERVICES_COMMAND, or a
    recipe from utils.remediation_actions.DISK_CLEANUP_RECIPES, or a
    fixed "systemctl restart <validated service name>" built from a
    name already checked against discover_running_services()'s own
    output) - it never receives, builds, or interprets Gemini output
    directly.

    send_ssm_command()/get_command_result() are also reused directly by
    the separate, human-only Run Command admin tool
    (api/run_command_manager.py), which - unlike every remediation
    caller above - passes genuinely free-form, human-typed command
    text. That tool's own module docstring explains why that's an
    intentional, separately-scoped exception to the "never free-form
    text" rule above, not a violation of it.

    A command/mutation call is only ever considered to have genuinely
    not happened when AWS itself couldn't even tell us the outcome
    (RemediationExecutionError below) - a command that ran and reached a
    real terminal status, even "Failed", is returned normally with that
    status, since that is informative, trustworthy evidence for the
    audit trail and the human reviewing it, not an ambiguous result
    that needs to be hidden or retried.
=========================================================
"""

import time

from botocore.exceptions import BotoCoreError, ClientError

from config.settings import (
    REMEDIATION_SSM_POLL_INTERVAL_SECONDS,
    REMEDIATION_SSM_POLL_TIMEOUT_SECONDS,
)
from utils.aws_clients import get_autoscaling_client, get_ec2_client, get_ssm_client
from utils.logger import get_logger

logger = get_logger(__name__)

ssm_client = get_ssm_client()
ec2_client = get_ec2_client()
autoscaling_client = get_autoscaling_client()

# Fixed, bounded command - never user/Gemini input. Lists only services
# systemd itself reports as genuinely active, one name per line, which
# utils.remediation_actions.validate_action()'s restart_service check
# then requires any proposed service_name to appear in.
DISCOVER_SERVICES_COMMAND = (
    "systemctl list-units --type=service --state=running --no-legend --no-pager "
    "| awk '{print $1}'"
)

TERMINAL_SSM_STATUSES = ("Success", "Failed", "Cancelled", "TimedOut")


class RemediationExecutionError(Exception):
    """Raised only when AWS itself could not tell us an outcome - the
    SendCommand/GetCommandInvocation/RebootInstances/SetDesiredCapacity
    API call failed outright, returned no command id, or our own poll
    timed out before the command reached a terminal status. A command
    that DID reach a terminal status (including "Failed") is returned
    normally, not raised - that is real, informative evidence, not an
    ambiguous non-result."""


def send_ssm_command(instance_id, command, comment=None):
    """Sends one fixed shell command to instance_id via SSM Run Command
    (document AWS-RunShellScript), returns the new command id. Raises
    RemediationExecutionError if SendCommand itself fails or returns no
    command id."""

    try:
        response = ssm_client.send_command(
            InstanceIds=[instance_id],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": [command]},
            Comment=(comment or "ai-sre-agent remediation")[:100],
        )
    except (BotoCoreError, ClientError) as exc:
        logger.error(f"send_command failed for instance {instance_id}: {exc}")
        raise RemediationExecutionError(f"send_command failed: {exc}") from exc

    command_id = response.get("Command", {}).get("CommandId")
    if not command_id:
        raise RemediationExecutionError("send_command returned no CommandId")

    return command_id


def get_command_result(command_id, instance_id, poll_timeout=None, poll_interval=None):
    """Polls GetCommandInvocation until command_id reaches one of
    TERMINAL_SSM_STATUSES or poll_timeout elapses. Returns
    {"status": ..., "stdout": ..., "stderr": ..., "exit_code": ...} for
    any terminal status reached - raises RemediationExecutionError only
    if the poll itself times out, or every GetCommandInvocation call
    fails (including the initial "command not yet registered" window,
    which is retried rather than treated as a failure)."""

    poll_timeout = REMEDIATION_SSM_POLL_TIMEOUT_SECONDS if poll_timeout is None else poll_timeout
    poll_interval = REMEDIATION_SSM_POLL_INTERVAL_SECONDS if poll_interval is None else poll_interval

    deadline = time.monotonic() + poll_timeout

    while time.monotonic() < deadline:

        try:
            response = ssm_client.get_command_invocation(CommandId=command_id, InstanceId=instance_id)
        except ClientError as exc:
            # InvocationDoesNotExist briefly right after send_command() -
            # the command hasn't registered with the instance yet; keep
            # polling rather than failing out immediately.
            if exc.response.get("Error", {}).get("Code") == "InvocationDoesNotExist":
                time.sleep(poll_interval)
                continue
            logger.error(f"get_command_invocation failed for command {command_id}: {exc}")
            raise RemediationExecutionError(f"get_command_invocation failed: {exc}") from exc
        except BotoCoreError as exc:
            logger.error(f"get_command_invocation failed for command {command_id}: {exc}")
            raise RemediationExecutionError(f"get_command_invocation failed: {exc}") from exc

        status = response.get("Status")

        if status in TERMINAL_SSM_STATUSES:
            return {
                "status": status,
                "stdout": response.get("StandardOutputContent", ""),
                "stderr": response.get("StandardErrorContent", ""),
                "exit_code": response.get("ResponseCode"),
            }

        time.sleep(poll_interval)

    logger.warning(f"SSM command {command_id} did not reach a terminal status within {poll_timeout}s.")
    raise RemediationExecutionError(f"command did not complete within {poll_timeout}s")


def discover_running_services(instance_id, poll_timeout=None, poll_interval=None):
    """Runs the fixed DISCOVER_SERVICES_COMMAND on instance_id, returns
    the list of running service names it reports. Raises
    RemediationExecutionError on anything that keeps this from being a
    trustworthy list (AWS-level failure, or the command itself reaching
    a non-Success terminal status) - callers must never treat that as
    "zero services running", since utils.remediation_actions.validate_action()
    uses this list to allowlist restart_service proposals and an empty
    list there would silently reject every proposal instead of
    surfacing the real problem."""

    command_id = send_ssm_command(instance_id, DISCOVER_SERVICES_COMMAND, comment="discover running services")
    result = get_command_result(command_id, instance_id, poll_timeout=poll_timeout, poll_interval=poll_interval)

    if result["status"] != "Success":
        raise RemediationExecutionError(
            f"service discovery command ended with status {result['status']}: {result['stderr']}"
        )

    return [line.strip() for line in result["stdout"].splitlines() if line.strip()]


def restart_service(instance_id, service_name, poll_timeout=None, poll_interval=None):
    """Restarts service_name on instance_id via a fixed
    "systemctl restart <service_name>" SSM command. service_name must
    already have been validated by
    utils.remediation_actions.validate_action() against
    discover_running_services()'s own output before this is called -
    this function does not re-check membership itself; it only builds
    the fixed command shape, never anything from unvalidated input."""

    command = f"systemctl restart {service_name}"
    command_id = send_ssm_command(instance_id, command, comment=f"restart {service_name}")
    return get_command_result(command_id, instance_id, poll_timeout=poll_timeout, poll_interval=poll_interval)


def clear_disk_space(instance_id, recipe_command, poll_timeout=None, poll_interval=None):
    """Runs recipe_command (one of the fixed, hardcoded strings in
    utils.remediation_actions.DISK_CLEANUP_RECIPES - never anything
    else) on instance_id via SSM Run Command."""

    command_id = send_ssm_command(instance_id, recipe_command, comment="clear disk space")
    return get_command_result(command_id, instance_id, poll_timeout=poll_timeout, poll_interval=poll_interval)


def reboot_instance(instance_id):
    """Reboots instance_id via EC2 RebootInstances. No polling - EC2
    does not report a terminal status for this call the way SSM Run
    Command does; the caller's own audit trail records only that the
    API call itself was accepted."""

    try:
        ec2_client.reboot_instances(InstanceIds=[instance_id])
    except (BotoCoreError, ClientError) as exc:
        logger.error(f"reboot_instances failed for instance {instance_id}: {exc}")
        raise RemediationExecutionError(f"reboot_instances failed: {exc}") from exc


def get_asg_bounds(asg_name):
    """Returns (min_size, max_size) for asg_name, or (None, None) if the
    ASG can't be found/described - callers must treat that the same as
    "no bounds available", never fabricate a default range. This is the
    ONLY read-only (non-mutating) function in this module - kept here
    rather than in collector/autoscaling.py because it exists solely to
    feed utils.remediation_actions.validate_action()'s scale_asg bounds
    check, not the general investigation pipeline."""

    try:
        response = autoscaling_client.describe_auto_scaling_groups(AutoScalingGroupNames=[asg_name])
    except (BotoCoreError, ClientError) as exc:
        logger.error(f"describe_auto_scaling_groups failed for ASG {asg_name}: {exc}")
        return None, None

    groups = response.get("AutoScalingGroups") or []
    if not groups:
        return None, None

    return groups[0].get("MinSize"), groups[0].get("MaxSize")


def set_asg_desired_capacity(asg_name, desired_capacity):
    """Sets asg_name's DesiredCapacity via Auto Scaling
    SetDesiredCapacity. desired_capacity must already have been
    validated against this ASG's own MinSize/MaxSize by
    utils.remediation_actions.validate_action() before this is called -
    this function does not re-check bounds itself, since AWS itself
    will reject an out-of-bounds value anyway and the validation is the
    security boundary, not this call."""

    try:
        autoscaling_client.set_desired_capacity(
            AutoScalingGroupName=asg_name,
            DesiredCapacity=desired_capacity,
            HonorCooldown=False,
        )
    except (BotoCoreError, ClientError) as exc:
        logger.error(f"set_desired_capacity failed for ASG {asg_name}: {exc}")
        raise RemediationExecutionError(f"set_desired_capacity failed: {exc}") from exc
