"""
=========================================================
AI SRE AGENT
Module : Remediation Manager
Purpose:
    Runs the OPTIONAL, explicitly user-triggered Remediation actions
    feature for an existing EC2/Auto Scaling Group infrastructure
    investigation. Mirrors api/log_investigation_manager.py's shape
    exactly (same investigation_id scheme, same async job-polling
    pattern), but is a three-step lifecycle instead of one-shot:

        propose()            - read-only. Gemini proposes at most one
                                action from the fixed allowlist in
                                utils/remediation_actions.py, validated
                                before persisting. No AWS mutation ever
                                happens here.
        approve_and_execute()- the ONLY path that mutates AWS. Re-reads
                                the live facts (running services / ASG
                                bounds) and re-validates the STORED
                                proposal against them again (defense in
                                depth against a stale or tampered
                                proposal_id) before dispatching to
                                collector/remediation.py.
        reject()              - audit-trail only, no AWS call.

    Every step, including propose() itself, is persisted via
    utils/remediation_store.py's append-only history - unlike Log
    Investigation's single-overwritten-latest-result model, this
    feature's whole point is a durable "who proposed/approved/executed
    what, and when" trail for the first feature in this codebase that
    can change real production state.

    Load Balancer investigations are not supported - none of the 4
    fixed actions have a meaningful target on an ALB directly.
=========================================================
"""

import json
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import collector.remediation as remediation_collector
from collector.remediation import RemediationExecutionError
from llm.llm_engine import LLMEngine
from llm.remediation_prompt_builder import RemediationPromptBuilder
from utils import remediation_store
from utils.dashboard_export import CONTEXT_DIR, REPORTS_DIR, find_run_id_for, load_run_summaries, mtime_dt
from utils.logger import get_logger
from utils.path_safety import validate_file_id
from utils.remediation_actions import (
    ACTION_TYPES,
    DISK_CLEANUP_RECIPES,
    RESTART_SERVICE,
    REBOOT_INSTANCE,
    SCALE_ASG,
    CLEAR_DISK_SPACE,
    RemediationValidationError,
    validate_action,
)

logger = get_logger("RemediationManager")

_SUPPORTED_RESOURCE_TYPES = ("EC2", "Auto Scaling Group")


class RemediationNotFoundError(Exception):
    """No report/context exists for the requested resource, investigation_id
    is malformed, or the requested proposal_id doesn't exist."""


class RemediationSupersededError(Exception):
    """The resource has been reinvestigated since the run_id encoded in
    investigation_id - mirrors LogInvestigationSupersededError; a
    remediation proposal must be grounded in evidence that still matches
    what's on disk, never a stale report."""


class RemediationUnsupportedResourceError(Exception):
    """This resource's type has no supported remediation action (only
    EC2/Auto Scaling Group are supported - a Load Balancer has no
    meaningful target for any of the 4 fixed actions)."""


class RemediationUnavailableError(Exception):
    """The Gemini call for this proposal failed/timed out. Nothing is
    persisted for a request that never got an answer."""


class RemediationInvalidStateError(Exception):
    """The requested proposal is not in "proposed" state - it was
    already approved, rejected, or executed, and cannot be decided on
    again."""


class RemediationExecutionFailedError(Exception):
    """approve_and_execute() re-validated the stored proposal
    successfully, but the actual AWS mutation call itself failed (see
    collector/remediation.py::RemediationExecutionError) - the proposal
    has already been marked "execution_failed" in the audit trail by
    the time this is raised."""


def _split_investigation_id(investigation_id: str):
    """Splits f"{run_id}__{resource_id}" AND validates every half for
    filesystem safety - mirrors
    api/log_investigation_manager.py::_split_investigation_id exactly."""
    if not investigation_id or "__" not in investigation_id:
        raise RemediationNotFoundError(f"Malformed investigation_id: {investigation_id!r}")
    run_id, _, resource_id = investigation_id.rpartition("__")
    if not run_id or not resource_id:
        raise RemediationNotFoundError(f"Malformed investigation_id: {investigation_id!r}")
    try:
        validate_file_id(run_id, "run_id")
        validate_file_id(resource_id, "resource_id")
        validate_file_id(investigation_id, "investigation_id")
    except ValueError as exc:
        raise RemediationNotFoundError(f"Malformed investigation_id: {exc}") from exc
    return run_id, resource_id


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def _parse_remediation_response(raw_response: str) -> Dict[str, Any]:
    """Parses the propose-step Gemini call's JSON response (see
    llm/remediation_prompt_builder.py's {"action", "params", "reason"}
    schema). Anything malformed degrades to a "no action proposed"
    result rather than raising - a bad/unparseable response from
    Gemini must never be treated as if it silently satisfied
    validate_action() for some real action; the ONLY path to an actual
    proposed action is a JSON object with a recognized "action" string,
    checked again as data below (never trusted blindly - the caller
    still passes action/params through validate_action() before persisting
    them as anything other than null)."""

    default = {"action": None, "params": {}, "reason": "The AI response could not be parsed."}

    try:
        data = json.loads(raw_response)
    except (json.JSONDecodeError, TypeError):
        return default

    if not isinstance(data, dict):
        return default

    action = data.get("action")
    params = data.get("params") if isinstance(data.get("params"), dict) else {}
    reason = data.get("reason") if isinstance(data.get("reason"), str) else ""

    if action is not None and action not in ACTION_TYPES:
        return {"action": None, "params": {}, "reason": reason or "The AI proposed an unrecognized action."}

    return {"action": action, "params": params, "reason": reason}


def _gather_facts(resource_type: str, resource_id: str):
    """Returns (running_services, asg_min, asg_max) - exactly the live
    facts utils.remediation_actions.validate_action() checks a proposal
    against. Only the fact relevant to this resource_type is ever
    populated; the other is left None/empty, so validate_action() will
    correctly refuse an action that doesn't apply to this resource type
    (e.g. scale_asg proposed for an EC2 instance has asg_min=asg_max=None
    and is rejected). A live-discovery failure (e.g. SSM not yet
    permitted) degrades to an empty/unavailable fact rather than
    raising - propose() must still be able to return SOME result (most
    likely action=null) instead of failing outright over a transient
    discovery problem."""

    if resource_type == "EC2":
        try:
            running_services = remediation_collector.discover_running_services(resource_id)
        except RemediationExecutionError as exc:
            logger.warning(f"Service discovery failed for {resource_id}, proceeding with none: {exc}")
            running_services = []
        return running_services, None, None

    # "Auto Scaling Group"
    asg_min, asg_max = remediation_collector.get_asg_bounds(resource_id)
    return [], asg_min, asg_max


def _dispatch_execution(action: str, params: Dict[str, Any], resource_id: str) -> Dict[str, Any]:
    """The only place that actually calls into collector/remediation.py's
    mutating functions - action/params have already been re-validated
    by the caller (approve_and_execute()) immediately before this runs."""

    if action == RESTART_SERVICE:
        return remediation_collector.restart_service(resource_id, params["service_name"])
    if action == REBOOT_INSTANCE:
        remediation_collector.reboot_instance(resource_id)
        return {"status": "accepted"}
    if action == SCALE_ASG:
        remediation_collector.set_asg_desired_capacity(resource_id, params["desired_capacity"])
        return {"status": "accepted"}
    # CLEAR_DISK_SPACE
    recipe_command = DISK_CLEANUP_RECIPES[params["recipe"]]
    return remediation_collector.clear_disk_space(resource_id, recipe_command)


class RemediationManager:

    def __init__(self):
        # Job tracking - mirrors api/log_investigation_manager.py's own
        # self._jobs/_jobs_lock exactly. Both propose() (one Gemini call
        # + possibly one SSM discovery call) and approve_and_execute()
        # (one SSM/EC2/ASG mutation call, possibly polled) can take
        # several seconds; running either synchronously inside the
        # FastAPI route handler ties up a Starlette threadpool thread
        # for the duration. reject() is deliberately NOT job-wrapped -
        # it is a pure, fast, local audit-trail update with no AWS call.
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._jobs_lock = threading.Lock()

    # ------------------------------------------------------------------
    # propose()
    # ------------------------------------------------------------------

    def propose(self, investigation_id: str) -> Dict[str, Any]:

        run_id, resource_id = _split_investigation_id(investigation_id)

        report_path = REPORTS_DIR / f"{resource_id}.json"
        context_path = CONTEXT_DIR / f"{resource_id}.json"

        if not report_path.exists() or not context_path.exists():
            raise RemediationNotFoundError(
                f"No investigation report found for resource '{resource_id}'. Run an "
                "investigation for this resource before proposing a remediation."
            )

        report = _read_json(report_path)
        raw_context = _read_json(context_path)

        if not report or not any(report.get(k) for k in ("summary", "root_cause", "severity")):
            raise RemediationNotFoundError(
                f"Resource '{resource_id}' has no completed RCA yet - this investigation "
                "is not ready for a remediation proposal."
            )

        # Same immutability/staleness cross-check as Log Investigation/
        # Follow-Up Q&A - reused unchanged, not reimplemented.
        current_run_id = find_run_id_for(load_run_summaries(), mtime_dt(report_path))
        if current_run_id and current_run_id != run_id:
            raise RemediationSupersededError(
                f"This report has been superseded by a newer investigation of "
                f"'{resource_id}' (run {current_run_id}). Reopen the current report to "
                "propose a remediation."
            )

        resource_type = raw_context.get("resource_type")
        if resource_type not in _SUPPORTED_RESOURCE_TYPES:
            raise RemediationUnsupportedResourceError(
                f"Remediation actions are not available for resource type {resource_type!r}."
            )

        running_services, asg_min, asg_max = _gather_facts(resource_type, resource_id)
        asg_bounds = {"min": asg_min, "max": asg_max} if asg_min is not None and asg_max is not None else None

        # Repeat-action awareness (see llm/remediation_prompt_builder.py's
        # module docstring): this investigation's OWN prior proposals,
        # read before this new one is appended, so Gemini can see what
        # was already tried and its outcome instead of proposing the
        # same failed fix again. Advisory only - never blocks a human
        # from re-approving the same action if they judge it's still
        # right (per explicit design decision).
        history = remediation_store.list_proposals(investigation_id)

        prompt = RemediationPromptBuilder().build_prompt(
            report, resource_type, running_services=running_services, asg_bounds=asg_bounds, history=history
        )

        try:
            raw_response = LLMEngine().analyze(prompt)
        except Exception as exc:
            logger.error(f"Remediation proposal Gemini call failed for investigation_id={investigation_id}: {exc}")
            raise RemediationUnavailableError(
                "The AI remediation proposal is temporarily unavailable. Please try again."
            ) from exc

        parsed = _parse_remediation_response(raw_response)
        action, params, reason = parsed["action"], parsed["params"], parsed["reason"]

        if action is not None:
            try:
                validated = validate_action(
                    action, params,
                    running_services=running_services if resource_type == "EC2" else None,
                    asg_min=asg_min, asg_max=asg_max,
                )
                action, params = validated["action"], validated["params"]
            except RemediationValidationError as exc:
                logger.info(f"Gemini-proposed remediation action rejected by validation: {exc}")
                action, params = None, {}
                reason = f"The AI proposed an action that failed validation ({exc}); no action is proposed."

        proposal_id = str(uuid.uuid4())
        record = remediation_store.append_proposal(
            investigation_id=investigation_id, proposal_id=proposal_id, run_id=run_id,
            resource_id=resource_id, resource_type=resource_type,
            action=action, params=params, reason=reason,
        )

        logger.info(
            f"remediation_propose investigation_id={investigation_id} proposal_id={proposal_id} "
            f"action={action} resource_type={resource_type}"
        )

        return record

    # ------------------------------------------------------------------
    # approve_and_execute()
    # ------------------------------------------------------------------

    def approve_and_execute(self, investigation_id: str, proposal_id: str) -> Dict[str, Any]:

        _split_investigation_id(investigation_id)  # validates shape; raises if malformed

        proposal = remediation_store.get_proposal(investigation_id, proposal_id)
        if proposal is None:
            raise RemediationNotFoundError(f"No proposal '{proposal_id}' found for this investigation.")

        if proposal["status"] != "proposed":
            raise RemediationInvalidStateError(
                f"Proposal '{proposal_id}' is already '{proposal['status']}' and cannot be approved again."
            )

        if proposal["action"] is None:
            raise RemediationInvalidStateError(f"Proposal '{proposal_id}' has no action to approve.")

        resource_id = proposal["resource_id"]
        resource_type = proposal["resource_type"]

        # Defense in depth: re-read the LIVE facts and re-validate the
        # STORED action/params against them again, right before
        # executing - never trust that what was true at propose time is
        # still true now (a service may have stopped, an ASG's bounds
        # may have changed) and never trust a proposal_id without
        # re-checking it, in case it were ever tampered with between
        # propose and approve.
        running_services, asg_min, asg_max = _gather_facts(resource_type, resource_id)

        try:
            validated = validate_action(
                proposal["action"], proposal["params"],
                running_services=running_services if resource_type == "EC2" else None,
                asg_min=asg_min, asg_max=asg_max,
            )
        except RemediationValidationError as exc:
            remediation_store.update_proposal(
                investigation_id, proposal_id, status="execution_failed",
                execution_result={"error": f"Re-validation at approval time failed: {exc}"},
            )
            raise RemediationExecutionFailedError(f"Re-validation at approval time failed: {exc}") from exc

        action, params = validated["action"], validated["params"]

        remediation_store.update_proposal(investigation_id, proposal_id, status="approved")

        try:
            execution_result = _dispatch_execution(action, params, resource_id)
        except RemediationExecutionError as exc:
            remediation_store.update_proposal(
                investigation_id, proposal_id, status="execution_failed",
                execution_result={"error": str(exc)},
            )
            logger.error(f"Remediation execution failed for proposal {proposal_id}: {exc}")
            raise RemediationExecutionFailedError(str(exc)) from exc

        updated = remediation_store.update_proposal(
            investigation_id, proposal_id, status="executed", execution_result=execution_result,
        )

        logger.info(
            f"remediation_execute investigation_id={investigation_id} proposal_id={proposal_id} "
            f"action={action} resource_id={resource_id} status=executed"
        )

        return updated

    # ------------------------------------------------------------------
    # reject() - no AWS call, not job-wrapped
    # ------------------------------------------------------------------

    def reject(self, investigation_id: str, proposal_id: str) -> Dict[str, Any]:

        _split_investigation_id(investigation_id)  # validates shape; raises if malformed

        proposal = remediation_store.get_proposal(investigation_id, proposal_id)
        if proposal is None:
            raise RemediationNotFoundError(f"No proposal '{proposal_id}' found for this investigation.")

        if proposal["status"] != "proposed":
            raise RemediationInvalidStateError(
                f"Proposal '{proposal_id}' is already '{proposal['status']}' and cannot be rejected."
            )

        return remediation_store.update_proposal(investigation_id, proposal_id, status="rejected")

    def get_proposals(self, investigation_id: str) -> List[Dict[str, Any]]:
        _split_investigation_id(investigation_id)  # validates shape; raises if malformed
        return remediation_store.list_proposals(investigation_id)

    # ------------------------------------------------------------------
    # Async job wrappers - mirror api/log_investigation_manager.py's
    # start_investigate()/_run_investigate_job()/_fail_job()/
    # get_job_status() exactly. propose()/approve_and_execute() are
    # themselves completely unchanged; this only moves WHERE they run.
    # ------------------------------------------------------------------

    def start_propose(self, investigation_id: str) -> Dict[str, Any]:
        job_id = str(uuid.uuid4())
        with self._jobs_lock:
            self._jobs[job_id] = {
                "job_id": job_id, "status": "QUEUED", "result": None,
                "error": None, "error_status": None,
            }
        thread = threading.Thread(target=self._run_propose_job, args=(job_id, investigation_id), daemon=True)
        thread.start()
        return {"job_id": job_id, "status": "QUEUED"}

    def _run_propose_job(self, job_id: str, investigation_id: str) -> None:
        with self._jobs_lock:
            self._jobs[job_id]["status"] = "RUNNING"
        try:
            result = self.propose(investigation_id)
        except RemediationNotFoundError as exc:
            self._fail_job(job_id, 404, str(exc))
            return
        except RemediationSupersededError as exc:
            self._fail_job(job_id, 409, str(exc))
            return
        except RemediationUnsupportedResourceError as exc:
            self._fail_job(job_id, 400, str(exc))
            return
        except RemediationUnavailableError as exc:
            self._fail_job(job_id, 503, str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - a job must never stay stuck RUNNING
            logger.error(f"Unexpected error in remediation propose job {job_id} for {investigation_id}")
            logger.exception(exc)
            self._fail_job(job_id, 502, f"Remediation proposal failed: {exc}")
            return
        with self._jobs_lock:
            self._jobs[job_id].update(status="COMPLETED", result=result)

    def start_approve_and_execute(self, investigation_id: str, proposal_id: str) -> Dict[str, Any]:
        job_id = str(uuid.uuid4())
        with self._jobs_lock:
            self._jobs[job_id] = {
                "job_id": job_id, "status": "QUEUED", "result": None,
                "error": None, "error_status": None,
            }
        thread = threading.Thread(
            target=self._run_approve_job, args=(job_id, investigation_id, proposal_id), daemon=True
        )
        thread.start()
        return {"job_id": job_id, "status": "QUEUED"}

    def _run_approve_job(self, job_id: str, investigation_id: str, proposal_id: str) -> None:
        with self._jobs_lock:
            self._jobs[job_id]["status"] = "RUNNING"
        try:
            result = self.approve_and_execute(investigation_id, proposal_id)
        except RemediationNotFoundError as exc:
            self._fail_job(job_id, 404, str(exc))
            return
        except RemediationInvalidStateError as exc:
            self._fail_job(job_id, 409, str(exc))
            return
        except RemediationExecutionFailedError as exc:
            self._fail_job(job_id, 502, str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - a job must never stay stuck RUNNING
            logger.error(f"Unexpected error in remediation approve job {job_id} for {investigation_id}")
            logger.exception(exc)
            self._fail_job(job_id, 502, f"Remediation execution failed: {exc}")
            return
        with self._jobs_lock:
            self._jobs[job_id].update(status="COMPLETED", result=result)

    def _fail_job(self, job_id: str, http_status: int, message: str) -> None:
        with self._jobs_lock:
            self._jobs[job_id].update(status="FAILED", error=message, error_status=http_status)

    def get_job_status(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None
