"""
=========================================================
AI SRE AGENT
Module : API
Purpose:
    Exposes the existing collector -> context builder -> analyzer ->
    dashboard export pipeline over HTTP for the AegisOps AI dashboard's
    Investigation launcher (see dashboard/services/CONTRACT.md,
    "Investigation actions" section, for the request/response contract
    these routes implement).

    Also serves the published dashboard feed (output/dashboard_feed/*.json)
    read-only, so RestApiDataSource (dashboard/services/data_source.py) has
    something to GET <base_url>/<file>.json against in REST mode - see
    CONTRACT.md for what each file contains. These routes only read files
    that utils/dashboard_export.py already wrote; they don't build or
    compute feed data themselves.

    Also exposes DELETE /executions for the History page's "Delete
    Selected" action (see utils/execution_cleanup.py for what actually gets
    removed) - this is the one write path here that isn't about starting an
    investigation.

    Reuses main.py's own Analyzer/collector entry points via
    InvestigationManager - no collection or analysis logic lives here.

    Auth: every route requires `Authorization: Bearer <key>` where the key
    is the AEGISOPS_REST_API_KEY environment variable (see api/auth.py -
    fail-closed: unset key means 503 for everything, never silently open).
    The dashboard sends this header from its own rest_api_key config, so
    set the same env var for both processes.

Run (from the ai-sre-agent/ project root, same cwd main.py expects):
    uvicorn api.app:app --host 0.0.0.0 --port 8000
=========================================================
"""

import json
from datetime import datetime
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

from api.auth import require_api_key
from api.investigation_manager import InvestigationBusyError, InvestigationManager
from utils.time_window import InvalidTimeWindowError, TimeWindow, validate_cloudtrail_age, validate_cloudwatch_age
from api.cost_explorer_manager import CostExplorerBusyError, CostExplorerManager
from api.resource_discovery import discover_resources
from api.follow_up_manager import (
    FollowUpManager,
    InvestigationNotFoundError,
)
from api.log_investigation_manager import (
    LogInvestigationManager,
    LogInvestigationNotFoundError,
)
from api.remediation_manager import (
    RemediationInvalidStateError,
    RemediationManager,
    RemediationNotFoundError,
)
from api.run_command_manager import (
    RunCommandExecutionError,
    RunCommandInvalidRequestError,
    RunCommandUnknownInstanceError,
    run_command,
)
from utils import run_command_store
from utils.dashboard_export import FEED_DIR, build_resources_json, load_current_contexts
from utils.cost_dashboard_export import FEED_DIR as COST_FEED_DIR
from utils.execution_cleanup import delete_executions

# dependencies=[require_api_key] applies the key check to EVERY route on
# the app, including any added later - no per-route annotation to forget.
# docs/openapi are disabled: this API has exactly one client (the
# dashboard, see dashboard/services/CONTRACT.md), so the auto-generated
# schema UI is pure attack-surface/information disclosure on a
# 0.0.0.0-bound listener.
app = FastAPI(
    title="AI SRE Agent API",
    dependencies=[Depends(require_api_key)],
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

manager = InvestigationManager()

# Cost Explorer is a completely separate pipeline (own collector, own
# Gemini analysis, own feed directory) - its own manager/lock so a cost
# refresh can never collide with an infra investigation.
cost_manager = CostExplorerManager()

# Follow-Up Questions - reads an EXISTING report/context, never collects
# new AWS telemetry and never starts an investigation. See
# api/follow_up_manager.py's module docstring for the investigation_id
# shape and the immutability guarantee.
follow_up_manager = FollowUpManager()

# Log Investigation - optional, explicitly user-triggered. Reads an
# EXISTING report/context (same as Follow-Up above), never collects
# metrics and never runs as part of a normal investigation. See
# api/log_investigation_manager.py's module docstring.
log_investigation_manager = LogInvestigationManager()

# Remediation actions - optional, explicitly user-triggered, human-approved.
# The only feature in this codebase that can mutate real AWS state. See
# api/remediation_manager.py's module docstring for the propose/approve/
# reject lifecycle and the allowlist/validation boundary it sits behind.
remediation_manager = RemediationManager()


class ResourceInvestigationRequest(BaseModel):
    resource_type: str
    resource_id: str
    # Single Resource Investigation's custom time-window feature (see
    # utils/time_window.py) - both optional, ISO-8601 strings with an
    # explicit offset/Z. Omitted (the default, and Full Investigation's
    # only option) keeps every collector's existing fixed-lookback
    # behavior unchanged. Given together, they bound CloudWatch and
    # CloudTrail collection to that exact window instead of "now."
    start_time: Optional[str] = None
    end_time: Optional[str] = None


class DeleteExecutionsRequest(BaseModel):
    run_ids: list[str]


class FollowUpQuestionRequest(BaseModel):
    question: str


@app.post("/investigation/full")
def start_full_investigation():
    try:
        return manager.start_full()
    except InvestigationBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.post("/investigation/resource")
def start_resource_investigation(payload: ResourceInvestigationRequest):
    time_window = None

    if payload.start_time or payload.end_time:
        if not (payload.start_time and payload.end_time):
            raise HTTPException(
                status_code=400,
                detail="start_time and end_time must both be given, or neither.",
            )
        try:
            start = datetime.fromisoformat(payload.start_time)
            end = datetime.fromisoformat(payload.end_time)
            time_window = TimeWindow(start=start, end=end)
            validate_cloudwatch_age(time_window)
            validate_cloudtrail_age(time_window)
        except (ValueError, InvalidTimeWindowError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    try:
        return manager.start_resource(payload.resource_type, payload.resource_id, time_window=time_window)
    except InvestigationBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.get("/investigation/status/{run_id}")
def get_investigation_status(run_id: str):
    status = manager.get_status(run_id)
    if status is None:
        raise HTTPException(status_code=404, detail="Unknown run_id")
    return status


@app.get("/investigation/resources")
def get_investigation_resources():
    """Live AWS resource discovery for the Single Resource Investigation
    picker - see api/resource_discovery.py. Deliberately independent of
    output/raw|context and of whether Full Investigation has ever run;
    AWS is queried directly on every call. Not to be confused with the
    existing GET /resources above, which reads output/context/*.json
    (a byproduct of a previous investigation) and is left untouched."""
    try:
        return discover_resources()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AWS resource discovery failed: {exc}")


@app.post("/investigation/{investigation_id}/follow-up")
def ask_follow_up_question(investigation_id: str, payload: FollowUpQuestionRequest):
    """investigation_id is f"{run_id}__{resource_id}" - the dashboard
    builds this from values it already has when rendering a completed
    report (see report_viewer.py). Never collects new AWS telemetry;
    only reads the existing report/context for that resource and asks
    Gemini about them - see api/follow_up_manager.py.

    Async (issue #8): the actual ~60s Gemini call runs on its own thread,
    not inside this request - returns {job_id, status: "QUEUED"}
    immediately, freeing the Starlette threadpool thread instantly
    instead of holding it for the full call. Poll
    GET /investigation/{investigation_id}/follow-up/jobs/{job_id}."""
    return follow_up_manager.start_ask(investigation_id, payload.question)


@app.get("/investigation/{investigation_id}/follow-up/jobs/{job_id}")
def get_follow_up_job(investigation_id: str, job_id: str):
    """Poll target for the job POST .../follow-up started. Always 200
    with a status field (QUEUED/RUNNING/COMPLETED/FAILED) while the
    job_id is known, mirroring GET /investigation/status/{run_id}'s own
    convention of surfacing FAILED as data, not as an HTTP error - only
    an unrecognized job_id (never issued, or the process restarted) is a
    404. A FAILED job's error_status is the exact code ask() itself would
    have raised, so the dashboard's existing per-status-code handling
    still applies unchanged."""
    job = follow_up_manager.get_job_status(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job_id")
    return job


@app.get("/investigation/{investigation_id}/follow-up")
def get_follow_up_conversation(investigation_id: str):
    """The existing conversation for this investigation, or an empty one
    if no follow-up question has been asked yet - lets the dashboard
    redisplay prior Q&A after a page reload."""
    try:
        return follow_up_manager.get_conversation(investigation_id)
    except InvestigationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/investigation/{investigation_id}/logs")
def investigate_logs(investigation_id: str):
    """Triggers the optional Log Investigation stage for this
    investigation_id (same f"{run_id}__{resource_id}" shape as Follow-Up
    above). Never collects new AWS telemetry for the normal RCA pipeline;
    only reads the existing report/context, then fetches a bounded log
    window on demand - see api/log_investigation_manager.py. Only ever
    called when a user explicitly clicks "Investigate Logs".

    Async (issue #8): the actual ~90s AWS-logs-fetch + Gemini call runs
    on its own thread, not inside this request - returns {job_id,
    status: "QUEUED"} immediately. Poll
    GET /investigation/{investigation_id}/logs/jobs/{job_id}."""
    return log_investigation_manager.start_investigate(investigation_id)


@app.get("/investigation/{investigation_id}/logs/jobs/{job_id}")
def get_log_investigation_job(investigation_id: str, job_id: str):
    """Poll target for the job POST .../logs started - same
    always-200-while-known, error_status-carries-the-real-code
    convention as GET .../follow-up/jobs/{job_id} above."""
    job = log_investigation_manager.get_job_status(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job_id")
    return job


@app.get("/investigation/{investigation_id}/logs")
def get_log_investigation_results(investigation_id: str):
    """The persisted Log Investigation result for this investigation, or
    {"investigated": false} if "Investigate Logs" has never been clicked
    for it - lets the dashboard redisplay a prior result after a page
    reload without re-running AWS/Gemini calls."""
    try:
        return log_investigation_manager.get_results(investigation_id)
    except LogInvestigationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/investigation/{investigation_id}/remediation/propose")
def propose_remediation(investigation_id: str):
    """Triggers the optional Remediation actions propose step for this
    investigation_id (same f"{run_id}__{resource_id}" shape as Log
    Investigation above). Read-only - reads the existing report/context
    and asks Gemini to propose at most one action from the fixed
    allowlist (utils/remediation_actions.py); no AWS mutation ever
    happens here. See api/remediation_manager.py's module docstring.

    Async: the Gemini call (+ possibly one SSM service-discovery call)
    runs on its own thread, not inside this request - returns {job_id,
    status: "QUEUED"} immediately. Poll
    GET /investigation/{investigation_id}/remediation/jobs/{job_id}."""
    return remediation_manager.start_propose(investigation_id)


@app.post("/investigation/{investigation_id}/remediation/{proposal_id}/approve")
def approve_remediation(investigation_id: str, proposal_id: str):
    """The ONLY route in this feature that can mutate AWS - requires an
    existing "proposed" proposal_id from propose() above. Re-validates
    the stored proposal against freshly-read live facts immediately
    before executing (see approve_and_execute()'s own docstring).

    Async, same convention as propose() above - poll
    GET /investigation/{investigation_id}/remediation/jobs/{job_id}."""
    return remediation_manager.start_approve_and_execute(investigation_id, proposal_id)


@app.post("/investigation/{investigation_id}/remediation/{proposal_id}/reject")
def reject_remediation(investigation_id: str, proposal_id: str):
    """Audit-trail only - no AWS call, so this runs synchronously rather
    than through the job-poll pattern the other two routes use."""
    try:
        return remediation_manager.reject(investigation_id, proposal_id)
    except RemediationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except RemediationInvalidStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.get("/investigation/{investigation_id}/remediation/jobs/{job_id}")
def get_remediation_job(investigation_id: str, job_id: str):
    """Poll target for the job either POST .../propose or POST
    .../{proposal_id}/approve started - same always-200-while-known,
    error_status-carries-the-real-code convention as the Log
    Investigation job routes above."""
    job = remediation_manager.get_job_status(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job_id")
    return job


@app.get("/investigation/{investigation_id}/remediation")
def get_remediation_history(investigation_id: str):
    """The full append-only propose/approve/reject/execute audit trail
    for this investigation - empty list if nothing has ever been
    proposed, lets the dashboard redisplay prior proposals after a page
    reload without re-running Gemini."""
    try:
        return {"investigation_id": investigation_id, "proposals": remediation_manager.get_proposals(investigation_id)}
    except RemediationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


class RunCommandRequest(BaseModel):
    command: str


@app.post("/instances/{instance_id}/run-command")
def run_instance_command(instance_id: str, body: RunCommandRequest):
    """Human-only, free-form admin tool - runs body.command on
    instance_id via SSM Run Command (AWS-RunShellScript). No Gemini
    involvement and no fixed action menu, unlike Remediation actions
    above: the human typing the command, and the dashboard's own
    confirmation step before this is ever called, are this endpoint's
    entire security boundary. See api/run_command_manager.py."""
    try:
        return run_command(instance_id, body.command)
    except RunCommandUnknownInstanceError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except RunCommandInvalidRequestError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RunCommandExecutionError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@app.get("/run-command/history")
def get_run_command_history():
    """The full append-only audit trail of every ad-hoc command ever
    run through run_instance_command() above, across all instances -
    newest last. Small by construction (this is a manual, human-driven
    tool), so no pagination."""
    return {"records": run_command_store.list_records()}


@app.get("/resources")
def get_resources():
    return build_resources_json(load_current_contexts())


@app.delete("/executions")
def delete_executions_endpoint(payload: DeleteExecutionsRequest):
    if not payload.run_ids:
        raise HTTPException(status_code=400, detail="run_ids must not be empty")

    running = sorted(
        run_id for run_id in payload.run_ids
        if (status := manager.get_status(run_id)) and status.get("status") in ("QUEUED", "RUNNING")
    )
    if running:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot delete running investigation(s): {', '.join(running)}",
        )

    result = delete_executions(payload.run_ids)
    if not result["deleted"]:
        raise HTTPException(status_code=404, detail="No matching executions found to delete")
    return result


# -----------------------------------------------------------------------
# Dashboard feed - read-only passthrough of output/dashboard_feed/*.json
# for RestApiDataSource. Every file here is written by
# utils.dashboard_export.export(); these routes never generate feed data.
# -----------------------------------------------------------------------

def _read_feed_file(filename: str):
    path = FEED_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"{filename} not found")
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


# RestApiDataSource.exists() (dashboard/services/data_source.py) HEADs these
# same paths before GETting them. FastAPI/Starlette's automatic "GET implies
# HEAD" support runs the GET handler and does not strip its body, so a plain
# @app.get route would send the full JSON payload on a HEAD request instead
# of an empty one. These explicit HEAD routes are registered before the
# matching GET route below so the router matches them first for HEAD
# requests - see Starlette's Router.app(), which dispatches to the first
# route whose (path, method) both match.

def _feed_exists_status(filename: str) -> int:
    return 200 if (FEED_DIR / filename).exists() else 404


@app.head("/summary.json")
def head_summary_feed():
    return Response(status_code=_feed_exists_status("summary.json"), media_type="application/json")


@app.head("/executions.json")
def head_executions_feed():
    return Response(status_code=_feed_exists_status("executions.json"), media_type="application/json")


@app.head("/collectors.json")
def head_collectors_feed():
    return Response(status_code=_feed_exists_status("collectors.json"), media_type="application/json")


@app.head("/reports.json")
def head_reports_feed():
    return Response(status_code=_feed_exists_status("reports.json"), media_type="application/json")


@app.head("/analytics.json")
def head_analytics_feed():
    return Response(status_code=_feed_exists_status("analytics.json"), media_type="application/json")


@app.head("/resources.json")
def head_resources_feed():
    return Response(status_code=_feed_exists_status("resources.json"), media_type="application/json")


@app.get("/summary.json")
def get_summary_feed():
    return _read_feed_file("summary.json")


@app.get("/executions.json")
def get_executions_feed():
    return _read_feed_file("executions.json")


@app.get("/collectors.json")
def get_collectors_feed():
    return _read_feed_file("collectors.json")


@app.get("/reports.json")
def get_reports_feed():
    return _read_feed_file("reports.json")


@app.get("/analytics.json")
def get_analytics_feed():
    return _read_feed_file("analytics.json")


@app.get("/resources.json")
def get_resources_feed():
    return _read_feed_file("resources.json")


# -----------------------------------------------------------------------
# Cost Explorer - completely separate pipeline/feed from everything above.
# POST /cost-explorer/refresh starts a fresh boto3 Cost Explorer query
# (collector -> CostAnalyzer -> cost_dashboard_export) in a background
# thread and returns {run_id, status, started_at} immediately -
# GET /cost-explorer/status/{run_id} polls its progress, mirroring
# /investigation/full + /investigation/status/{run_id} exactly. The other
# GET/HEAD routes below are pure passthroughs of
# output/cost/dashboard_feed/*.json, exactly like the infra feed routes
# above are for output/dashboard_feed/.
# -----------------------------------------------------------------------

class CostRefreshRequest(BaseModel):
    # All optional. from_date/to_date are only meaningful together: the
    # user-selected Month/Period Comparison range from the dashboard's
    # date pickers. tag_key (independent of from_date/to_date) requests a
    # tag-based cost allocation breakdown for ANY real AWS Cost
    # Allocation Tag - never hardcoded to one business tag. Omitted
    # entirely (or an empty {} body, which is what every existing caller
    # already sends) -> the refresh behaves exactly as it did before
    # these features existed, so no existing caller breaks.
    from_date: Optional[str] = None
    to_date: Optional[str] = None
    tag_key: Optional[str] = None


@app.post("/cost-explorer/refresh")
def refresh_cost_explorer(payload: Optional[CostRefreshRequest] = None):
    from_date = payload.from_date if payload else None
    to_date = payload.to_date if payload else None
    tag_key = payload.tag_key if payload else None
    try:
        return cost_manager.start_refresh(from_date=from_date, to_date=to_date, tag_key=tag_key)
    except CostExplorerBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.get("/cost-explorer/status/{run_id}")
def get_cost_explorer_status(run_id: str):
    status = cost_manager.get_status(run_id)
    if status is None:
        raise HTTPException(status_code=404, detail="Unknown run_id")
    return status


def _read_cost_feed_file(filename: str):
    path = COST_FEED_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"{filename} not found")
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def _cost_feed_exists_status(filename: str) -> int:
    return 200 if (COST_FEED_DIR / filename).exists() else 404


@app.head("/cost-explorer/summary")
def head_cost_summary_feed():
    return Response(status_code=_cost_feed_exists_status("summary.json"), media_type="application/json")


@app.head("/cost-explorer/history")
def head_cost_history_feed():
    return Response(status_code=_cost_feed_exists_status("history.json"), media_type="application/json")


@app.head("/cost-explorer/credits")
def head_cost_credits_feed():
    return Response(status_code=_cost_feed_exists_status("credits.json"), media_type="application/json")


@app.head("/cost-explorer/services")
def head_cost_services_feed():
    return Response(status_code=_cost_feed_exists_status("services.json"), media_type="application/json")


@app.head("/cost-explorer/regions")
def head_cost_regions_feed():
    return Response(status_code=_cost_feed_exists_status("regions.json"), media_type="application/json")


@app.head("/cost-explorer/anomalies")
def head_cost_anomalies_feed():
    return Response(status_code=_cost_feed_exists_status("anomalies.json"), media_type="application/json")


@app.head("/cost-explorer/tags")
def head_cost_tags_feed():
    return Response(status_code=_cost_feed_exists_status("tags.json"), media_type="application/json")


@app.head("/cost-explorer/forecast")
def head_cost_forecast_feed():
    return Response(status_code=_cost_feed_exists_status("forecast.json"), media_type="application/json")


@app.head("/cost-explorer/comparison")
def head_cost_comparison_feed():
    return Response(status_code=_cost_feed_exists_status("comparison.json"), media_type="application/json")


@app.head("/cost-explorer/report")
def head_cost_report_feed():
    return Response(status_code=_cost_feed_exists_status("report.json"), media_type="application/json")


@app.get("/cost-explorer/summary")
def get_cost_summary_feed():
    return _read_cost_feed_file("summary.json")


@app.get("/cost-explorer/history")
def get_cost_history_feed():
    return _read_cost_feed_file("history.json")


@app.get("/cost-explorer/credits")
def get_cost_credits_feed():
    return _read_cost_feed_file("credits.json")


@app.get("/cost-explorer/services")
def get_cost_services_feed():
    return _read_cost_feed_file("services.json")


@app.get("/cost-explorer/regions")
def get_cost_regions_feed():
    return _read_cost_feed_file("regions.json")


@app.get("/cost-explorer/anomalies")
def get_cost_anomalies_feed():
    return _read_cost_feed_file("anomalies.json")


@app.get("/cost-explorer/tags")
def get_cost_tags_feed():
    # May legitimately be `null` (valid JSON) when no tag key has been
    # requested yet - _read_cost_feed_file() only 404s when the file
    # itself is missing, not when its content is null.
    return _read_cost_feed_file("tags.json")


@app.get("/cost-explorer/forecast")
def get_cost_forecast_feed():
    # May legitimately be `null` when no refresh has ever run with
    # forecasting enabled (see collector/cost_explorer.py's
    # get_cost_forecast()) - same null-vs-missing convention as tags/comparison.
    return _read_cost_feed_file("forecast.json")


@app.get("/cost-explorer/comparison")
def get_cost_comparison_feed():
    # May legitimately be `null` (valid JSON) when no comparison has
    # been requested yet - _read_cost_feed_file() only 404s when the
    # file itself is missing, not when its content is null.
    return _read_cost_feed_file("comparison.json")


@app.get("/cost-explorer/report")
def get_cost_report_feed():
    return _read_cost_feed_file("report.json")
