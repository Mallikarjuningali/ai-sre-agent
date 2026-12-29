"""
=========================================================
AI SRE AGENT
Module : Log Investigation Manager
Purpose:
    Runs the OPTIONAL, explicitly user-triggered Log Investigation stage
    for an existing EC2/ALB/ASG infrastructure investigation. Completely
    separate from api/investigation_manager.py (which runs the normal
    collectors -> Gemini RCA pipeline) - this module never collects
    metrics, never runs during a normal Full/Single Resource Investigation,
    and is invoked only when a user explicitly clicks "Investigate Logs".

    Sequence: read the EXISTING report + context (read-only, same files
    api/follow_up_manager.py already reads) -> derive a bounded incident
    window (utils/incident_window.py) -> discover/fetch the resource
    type's real log source (collector/logs.py) -> reduce it locally
    (context/log_evidence_builder.py) -> sanitize it through the NEW,
    ISOLATED Log Sanitizer (llm/log_sanitizer.py) -> build a prompt
    (llm/log_prompt_builder.py) -> call the existing, unchanged
    llm/llm_engine.py::LLMEngine -> persist (utils/log_investigation_store.py)
    -> return a structured result.

    investigation_id is the same f"{run_id}__{resource_id}" scheme
    Follow-Up Q&A already established, and the same immutability/
    staleness cross-check (find_run_id_for against the report's own
    advisory run_id) is reused here unchanged - the original RCA report
    is never written to by this feature; a Log Investigation result is
    always a separate, sibling artifact.
=========================================================
"""

import json
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import collector.logs as log_collector
from collector.logs import LogInsightsUnavailableError
from config.settings import REGION, LOG_MAX_ASG_MEMBER_INSTANCES_SCANNED, MAX_LOG_INVESTIGATION_AGE_DAYS
from context.evidence_gap import assess_evidence_gap, build_log_investigation_plan
from llm.log_query_prompt_builder import LogQueryPromptBuilder
from utils.log_insights_query import (
    FilterValidationError,
    build_fallback_filter,
    build_query as build_log_insights_query,
    validate_filter_expression,
)
from context.log_evidence_builder import (
    build_evidence_package,
    empty_evidence_package,
    relevance_tokens_for_report,
    event_is_relevant,
)
from llm.log_prompt_builder import LogPromptBuilder
from llm.log_sanitizer import LogSanitizer
from llm.llm_engine import LLMEngine
from utils import log_investigation_store
from utils.dashboard_export import CONTEXT_DIR, REPORTS_DIR, find_run_id_for, load_run_summaries, mtime_dt
from utils.incident_window import resolve_analysis_window
from utils.logger import get_logger
from utils.path_safety import validate_file_id

logger = get_logger("LogInvestigationManager")

_SUPPORTED_RESOURCE_TYPES = ("EC2", "Load Balancer", "Auto Scaling Group")


class LogInvestigationNotFoundError(Exception):
    """No report/context exists for the requested resource, or
    investigation_id is malformed."""


class LogInvestigationSupersededError(Exception):
    """The resource has been reinvestigated since the run_id encoded in
    investigation_id - the original report is immutable, so a log
    investigation cannot be grounded in evidence that no longer matches
    what's on disk."""


class LogInvestigationUnsupportedResourceError(Exception):
    """This resource's type has no supported log source design (only
    EC2/Load Balancer/Auto Scaling Group are supported)."""


class LogInvestigationWindowTooOldError(Exception):
    """The metric investigation being log-investigated used a custom
    time window (utils/time_window.py) that starts further back than
    MAX_LOG_INVESTIGATION_AGE_DAYS - raw log/access-log volume over a
    wide range is too large to fetch and reason over in one pass, so
    this feature refuses outright rather than attempt a partial or
    silently-narrowed scan."""


class LogInvestigationUnavailableError(Exception):
    """The Gemini call for this log analysis failed/timed out. Nothing is
    persisted for a request that never got an answer - the evidence
    package that was already gathered is simply discarded, matching
    Follow-Up Q&A's own "don't persist a half-finished result" behavior."""


def _split_investigation_id(investigation_id: str):
    """Splits f"{run_id}__{resource_id}" AND validates every half for
    filesystem safety (issue #1) - mirrors
    api/follow_up_manager.py::_split_investigation_id; a shape-only check
    admits traversal strings like "run__../../x" that would otherwise be
    joined into output/reports/ and output/log_investigations/ paths."""
    if not investigation_id or "__" not in investigation_id:
        raise LogInvestigationNotFoundError(f"Malformed investigation_id: {investigation_id!r}")
    run_id, _, resource_id = investigation_id.rpartition("__")
    if not run_id or not resource_id:
        raise LogInvestigationNotFoundError(f"Malformed investigation_id: {investigation_id!r}")
    try:
        validate_file_id(run_id, "run_id")
        validate_file_id(resource_id, "resource_id")
        validate_file_id(investigation_id, "investigation_id")
    except ValueError as exc:
        raise LogInvestigationNotFoundError(f"Malformed investigation_id: {exc}") from exc
    return run_id, resource_id


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def _relevant_count(events, tokens, tokens_by_source=None):
    """How many of these events match the SAME relevance tokens
    context/log_evidence_builder.py::build_evidence_package() will use for
    the merged reduction - reusing its own exported event_is_relevant(),
    never a second, parallel definition of relevance. Used only for
    per-source bookkeeping in `sources[]`, so this count stays consistent
    with the final evidence package's own relevant_events."""
    return sum(1 for e in events if event_is_relevant(e, tokens, tokens_by_source))


def _classify_source_type(source_name: Optional[str], candidate_keys) -> Optional[str]:
    """Matches a REAL discovered source identifier (e.g. an actual
    CloudWatch Logs group name) against the investigation plan's ABSTRACT
    source-type keys (e.g. "nginx_error", "nginx_access", "systemd_nginx")
    using real AWS log-group-naming conventions as a heuristic: splitting
    the abstract key into tokens ("nginx", "error") and checking whether
    ALL of those tokens appear (case-insensitive) in the real name.
    Returns the first matching key, or None if no key's tokens all appear
    - in which case the caller applies no investigation-specific filter
    for that source (generic relevance detection still applies), rather
    than guessing or applying every category's terms to every source."""

    if not source_name:
        return None
    haystack = source_name.lower()
    for key in candidate_keys:
        tokens = [t for t in key.lower().split("_") if t]
        if tokens and all(token in haystack for token in tokens):
            return key
    return None


def _merge_filters_by_source(plan: Dict[str, Any]) -> Dict[str, list]:
    """Unions every component's "filters_by_source" (see
    context/evidence_gap.py::build_log_investigation_plan) into one
    {source_type_name: [terms]} map - the actual investigation-specific
    filter set the plan hands to relevance filtering, keyed by the same
    abstract source-type names _classify_source_type() resolves discovered
    sources against."""

    merged: Dict[str, list] = {}
    for component in plan.get("components") or []:
        for source_type, terms in (component.get("filters_by_source") or {}).items():
            existing = merged.setdefault(source_type, [])
            for term in terms:
                if term not in existing:
                    existing.append(term)
    return merged


def _resolve_ec2_filter_expression(report: Dict[str, Any], tokens, resource_type: str) -> Optional[str]:
    """Best-effort Gemini-proposed CloudWatch Logs Insights filter
    condition (see llm/log_query_prompt_builder.py), closing the
    "vocabulary gap" the literal `tokens` table can't - validated with
    utils.log_insights_query.validate_filter_expression() before use.

    Falls back to build_fallback_filter(tokens) - a deterministic,
    Gemini-free OR-chain of the SAME literal tokens the rest of this
    module already uses - on ANY failure: the Gemini call erroring or
    timing out, a malformed response, or a proposal that fails
    validation. Never raises, and never lets an unvalidated string reach
    AWS; this call is purely best-effort on top of an already-working
    feature, not a required step."""

    try:
        prompt = LogQueryPromptBuilder().build_prompt(report, resource_type)
        raw_response = LLMEngine().analyze(prompt)
        proposed = _parse_query_response(raw_response)
        if proposed:
            return validate_filter_expression(proposed)
    except FilterValidationError as exc:
        logger.info(f"Gemini-proposed log filter rejected by validation, falling back: {exc}")
    except Exception as exc:  # noqa: BLE001 - this call is purely best-effort
        logger.warning(f"Log query generation failed, falling back to literal tokens: {exc}")

    return build_fallback_filter(tokens)


def _fetch_ec2_events(resource_id: str, window: Dict[str, Any], tokens, report: Dict[str, Any], source_hints=None, filters_by_source=None):
    """Returns (raw_events, log_source, limitation_or_none, sources,
    pre_filtered). source_hints (from context/evidence_gap.py)
    prioritizes which discovered log groups are investigated first -
    never changes WHETHER a source is found, only WHICH ones are
    preferred; up to LOG_MAX_EC2_SOURCES_PER_INVESTIGATION distinct
    sources may be investigated (see
    collector/logs.py::discover_ec2_log_sources). Each event's "source"
    is set to the investigation plan's own abstract source-type name
    (e.g. "nginx_error") when the discovered log group's real name can
    be confidently classified against it (see _classify_source_type) -
    this is what lets build_evidence_package() apply that source's own
    filters_by_source terms to exactly these events, never to unrelated
    sources.

    Each discovered log group is queried with a CloudWatch Logs Insights
    query (see collector/logs.py::run_log_insights_query) scoped to that
    group's own instance-named stream, using a filter condition resolved
    by _resolve_ec2_filter_expression() above - this replaces the old
    flat, unfiltered fetch_ec2_log_events() call so a noisy log group's
    relevant lines are found server-side instead of downloaded wholesale
    and filtered after the fact. pre_filtered=True tells
    build_evidence_package() these events are already relevance-filtered
    by construction, so it must not re-apply its own literal-keyword
    filter on top (see that function's own docstring for why that would
    silently drop genuinely relevant results)."""

    discovered = log_collector.discover_ec2_log_sources(resource_id, source_hints=source_hints)
    filters_by_source = filters_by_source or {}

    if not discovered:
        reason = "Logs unavailable for this resource - no configured CloudWatch Logs stream was found for this instance."
        sources = [{"type": "cloudwatch_logs", "name": None, "status": "not_discoverable", "events_found": 0, "relevant_events": 0}]
        return [], "unavailable", reason, sources, False

    filter_expression = _resolve_ec2_filter_expression(report, tokens, resource_type="EC2")

    raw_events = []
    sources = []
    any_insights_fallback = False

    for candidate in discovered:
        used_insights = False

        if filter_expression:
            query_string = build_log_insights_query(filter_expression, log_stream=candidate["log_stream"])
            try:
                events = log_collector.run_log_insights_query(
                    candidate["log_group"], query_string, window["start"], window["end"]
                )
                used_insights = True
            except LogInsightsUnavailableError as exc:
                # The query could not be EXECUTED (e.g. a missing
                # logs:StartQuery permission) - this is NOT the same as
                # "ran fine, found nothing" (see that exception's
                # docstring). Falling back to the flat fetch means a
                # real IAM/AWS problem still surfaces real log content
                # instead of a misleadingly clean "0 events found".
                logger.warning(
                    f"Logs Insights unavailable for {candidate['log_group']} ({exc}) - "
                    f"falling back to flat log fetch."
                )
                any_insights_fallback = True
                events = log_collector.fetch_ec2_log_events(
                    candidate["log_group"], candidate["log_stream"], window["start"], window["end"]
                )
        else:
            events = log_collector.fetch_ec2_log_events(
                candidate["log_group"], candidate["log_stream"], window["start"], window["end"]
            )

        source_type = _classify_source_type(candidate["log_group"], filters_by_source.keys()) or candidate["log_group"]
        for event in events:
            event["source"] = source_type
        raw_events.extend(events)
        sources.append({
            "type": "cloudwatch_logs", "name": candidate["log_group"], "status": "available",
            "events_found": len(events),
            "relevant_events": len(events) if used_insights else _relevant_count(events, tokens, filters_by_source),
        })

    # If ANY candidate had to fall back to the flat, unfiltered fetch,
    # the batch as a whole can no longer be trusted as "every event here
    # is already relevant by construction" - the Insights-filtered
    # candidates would wrongly skip literal-keyword filtering alongside
    # the fallback candidate's unfiltered noise. Falling back to the
    # pre-Insights default (re-apply the literal filter to everything)
    # is the same behavior this whole feature started from, not a
    # regression - it only gives up the Insights-only upside for this
    # one batch, never silently keeps noise.
    pre_filtered_relevant = bool(filter_expression) and not any_insights_fallback

    return raw_events, "cloudwatch_logs", None, sources, pre_filtered_relevant


def _fetch_alb_events(resource_id: str, window: Dict[str, Any], tokens, filters_by_source=None):
    filters_by_source = filters_by_source or {}
    lb_arn = log_collector.resolve_alb_arn(resource_id)
    if lb_arn is None:
        reason = "Logs unavailable for this resource - the load balancer could not be found."
        return [], "unavailable", reason, [{"type": "alb_access_log", "name": resource_id, "status": "not_discoverable", "events_found": 0, "relevant_events": 0}]

    access_log_config = log_collector.discover_alb_access_log_config(lb_arn)
    if access_log_config is None:
        reason = "Logs unavailable for this resource - ALB access logging is not enabled for this load balancer."
        return [], "unavailable", reason, [{"type": "alb_access_log", "name": resource_id, "status": "not_configured", "events_found": 0, "relevant_events": 0}]

    events = log_collector.fetch_alb_access_logs(
        access_log_config["bucket"], access_log_config["prefix"], REGION, window["start"], window["end"]
    )
    for event in events:
        event["source"] = "alb_access_log"
    sources = [{
        "type": "alb_access_log", "name": access_log_config["bucket"], "status": "available",
        "events_found": len(events), "relevant_events": _relevant_count(events, tokens, filters_by_source),
    }]
    return events, "alb_access_logs", None, sources


def _fetch_asg_events(resource_id: str, raw_context: Dict[str, Any], window: Dict[str, Any], tokens, source_hints=None, filters_by_source=None):
    """ASG scaling activities are always a real, queryable source for any
    existing ASG (no "enabled" flag to check, unlike ALB access logs) -
    this is never reported "unavailable"; an ASG with no activity in the
    window legitimately returns zero events. Member-instance CloudWatch
    Logs are attempted additionally, bounded, and purely additive - their
    absence never downgrades the primary asg_scaling_activity source.
    source_hints prioritizes each member instance's log group the same
    way it does for a standalone EC2 investigation."""

    filters_by_source = filters_by_source or {}

    activity_events = list(log_collector.discover_asg_scaling_activities(resource_id, window["start"], window["end"]))
    for event in activity_events:
        event["source"] = "asg_scaling_activity"
    sources = [{
        "type": "asg_scaling_activity", "name": resource_id, "status": "available",
        "events_found": len(activity_events), "relevant_events": _relevant_count(activity_events, tokens, filters_by_source),
    }]

    events = list(activity_events)

    instances = ((raw_context.get("context") or {}).get("instances") or [])[:LOG_MAX_ASG_MEMBER_INSTANCES_SCANNED]
    for instance in instances:
        instance_id = instance.get("instance_id")
        if not instance_id:
            continue
        log_source_ref = log_collector.discover_ec2_log_source(instance_id, source_hints=source_hints)
        if log_source_ref is None:
            sources.append({
                "type": "cloudwatch_logs", "name": instance_id, "status": "not_discoverable",
                "events_found": 0, "relevant_events": 0,
            })
            continue
        member_events = log_collector.fetch_ec2_log_events(
            log_source_ref["log_group"], log_source_ref["log_stream"], window["start"], window["end"]
        )
        member_source_type = _classify_source_type(log_source_ref["log_group"], filters_by_source.keys()) or log_source_ref["log_group"]
        for event in member_events:
            event["source"] = member_source_type
        events.extend(member_events)
        sources.append({
            "type": "cloudwatch_logs", "name": log_source_ref["log_group"], "status": "available",
            "events_found": len(member_events), "relevant_events": _relevant_count(member_events, tokens, filters_by_source),
        })

    return events, "asg_scaling_activities", None, sources


def _parse_query_response(raw_response: str) -> Optional[str]:
    """Parses the query-generation Gemini call's JSON response (see
    llm/log_query_prompt_builder.py's {"filter_expression": ""} schema)
    into the proposed string, or None for anything malformed/empty.
    Never raises - a bad response from this SUPPLEMENTARY call must
    degrade to the deterministic fallback in
    _resolve_ec2_filter_expression(), never fail the whole Log
    Investigation. The returned string is NOT yet validated - the
    caller must still pass it through
    utils.log_insights_query.validate_filter_expression() before use."""

    try:
        data = json.loads(raw_response)
    except (json.JSONDecodeError, TypeError):
        return None

    if not isinstance(data, dict):
        return None

    expression = data.get("filter_expression")
    if not isinstance(expression, str) or not expression.strip():
        return None

    return expression


def _parse_log_response(raw_response: str) -> Dict[str, Any]:
    """Parses Gemini's JSON response into the log-analysis schema. Never
    crashes on a malformed response - falls back to an honest message and
    marks parsed=False, mirroring api/follow_up_manager.py::_parse_response's
    same graceful-degradation style."""

    fallback_status = {"found": [], "not_found": [], "unavailable": [], "truncated": []}
    fallback_correlation = {"supports_existing_rca": False, "contradicts_existing_rca": False, "new_findings": [], "reasoning": ""}

    try:
        data = json.loads(raw_response)
    except (json.JSONDecodeError, TypeError):
        return {
            "log_analysis_summary": (
                "The log evidence was gathered, but the AI could not produce a well-formed "
                "analysis for it. Please try again."
            ),
            "materially_changes_rca": False, "updated_root_cause": None, "updated_confidence": None,
            "established_by_logs": None,
            "evidence_citations": [], "uncertainty": ["Gemini's response could not be parsed."],
            "evidence_status": fallback_status, "correlation": fallback_correlation, "parsed": False,
        }

    if not isinstance(data, dict) or not data.get("log_analysis_summary"):
        return {
            "log_analysis_summary": (
                "The log evidence was gathered, but the AI did not return a usable analysis. "
                "Please try again."
            ),
            "materially_changes_rca": False, "updated_root_cause": None, "updated_confidence": None,
            "established_by_logs": None,
            "evidence_citations": [], "uncertainty": ["Gemini's response was missing a summary."],
            "evidence_status": fallback_status, "correlation": fallback_correlation, "parsed": False,
        }

    return {
        "log_analysis_summary": data["log_analysis_summary"],
        "materially_changes_rca": bool(data.get("materially_changes_rca", False)),
        "updated_root_cause": data.get("updated_root_cause"),
        "updated_confidence": data.get("updated_confidence"),
        "established_by_logs": data.get("established_by_logs"),
        "evidence_citations": data.get("evidence_citations") or [],
        "uncertainty": data.get("uncertainty") or [],
        "evidence_status": {**fallback_status, **(data.get("evidence_status") or {})},
        "correlation": {**fallback_correlation, **(data.get("correlation") or {})},
        "parsed": True,
    }


def _reject_if_window_too_old(raw_context: Dict[str, Any]) -> None:
    """Raises LogInvestigationWindowTooOldError if the metric
    investigation's own requested_time_window (persisted by
    collector/cloudwatch.py etc., see context/context_builder.py) starts
    further back than MAX_LOG_INVESTIGATION_AGE_DAYS.

    Deliberately reads requested_time_window - the REAL window the user
    asked for at investigation time - rather than trying to derive an
    age from the metric history's own "HH:MM"-only timestamps the way
    utils/incident_window.py does; that would be unreliable for a window
    more than a day or two old (see the "beyond 30 days it differs"
    design discussion this cap came out of). No requested_time_window
    (the default, no-custom-window investigation) always passes - its
    metrics only ever cover the last hour."""

    window = (raw_context.get("context") or {}).get("requested_time_window")
    if not window or not window.get("start"):
        return

    start = datetime.fromisoformat(window["start"])
    age_days = (datetime.now(timezone.utc) - start).days

    if age_days > MAX_LOG_INVESTIGATION_AGE_DAYS:
        raise LogInvestigationWindowTooOldError(
            f"This investigation's time window starts {age_days} days ago - "
            f"only logs from the last {MAX_LOG_INVESTIGATION_AGE_DAYS} days can be "
            "analyzed. Re-run the investigation with a more recent time window to "
            "investigate its logs."
        )


def _established_by_investigation(report: Dict[str, Any]) -> str:
    """Deterministic, code-computed echo of what the ORIGINAL metric-
    based investigation already established - assembled verbatim from the
    existing report (never regenerated, reinterpreted, or handed to
    Gemini to restate) - see llm/log_prompt_builder.py's own
    "EXISTING RCA" section, which is the prompt-side counterpart of this
    same fact."""
    if report.get("root_cause"):
        return str(report["root_cause"])
    if report.get("summary"):
        return str(report["summary"])
    return "The existing investigation did not record a root cause or summary."


class LogInvestigationManager:

    def __init__(self):
        # Job tracking (issue #8) - investigate() makes a real ~90s
        # AWS-logs-fetch + Gemini call; running it synchronously inside
        # the FastAPI route handler ties up a Starlette threadpool thread
        # for the whole duration, and enough concurrent calls exhaust that
        # pool for every route on the API. start_investigate() instead
        # launches investigate() on its own thread (outside Starlette's
        # pool entirely) and returns immediately with a job_id; the route
        # handler polls get_job_status() - mirrors
        # api/follow_up_manager.py's own start_ask()/get_job_status(), and
        # api/investigation_manager.py's run_id/thread/status pattern
        # before that.
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._jobs_lock = threading.Lock()

    def investigate(self, investigation_id: str) -> Dict[str, Any]:

        run_id, resource_id = _split_investigation_id(investigation_id)

        report_path = REPORTS_DIR / f"{resource_id}.json"
        context_path = CONTEXT_DIR / f"{resource_id}.json"

        if not report_path.exists() or not context_path.exists():
            raise LogInvestigationNotFoundError(
                f"No investigation report found for resource '{resource_id}'. Run an "
                "investigation for this resource before investigating logs."
            )

        report = _read_json(report_path)
        raw_context = _read_json(context_path)

        if not report or not any(report.get(k) for k in ("summary", "root_cause", "severity")):
            raise LogInvestigationNotFoundError(
                f"Resource '{resource_id}' has no completed RCA yet - this investigation "
                "is not ready for log investigation."
            )

        # Same immutability/staleness cross-check as Follow-Up Q&A (see
        # api/follow_up_manager.py) - reused unchanged, not reimplemented.
        current_run_id = find_run_id_for(load_run_summaries(), mtime_dt(report_path))
        if current_run_id and current_run_id != run_id:
            raise LogInvestigationSupersededError(
                f"This report has been superseded by a newer investigation of "
                f"'{resource_id}' (run {current_run_id}). Reopen the current report to "
                "investigate logs."
            )

        resource_type = raw_context.get("resource_type")
        if resource_type not in _SUPPORTED_RESOURCE_TYPES:
            raise LogInvestigationUnsupportedResourceError(
                f"Log investigation is not available for resource type {resource_type!r}."
            )

        _reject_if_window_too_old(raw_context)

        # Evidence-gap assessment: purely mechanical text matching against
        # the EXISTING RCA's own wording (see context/evidence_gap.py) -
        # never a metric threshold, never a root-cause conclusion. Used
        # only to (a) prioritize which discovered log source(s) to
        # investigate when a resource has more than one, and (b) tell
        # Gemini WHY this log evidence was fetched. "Investigate Logs"
        # remains a fully optional, user-triggered action regardless of
        # gap_detected - this assessment never blocks or skips the action
        # the user asked for, per the feature's own design.
        gap = assess_evidence_gap(report)
        plan = build_log_investigation_plan(report, resource_type)
        tokens, _categories = relevance_tokens_for_report(report)
        filters_by_source = _merge_filters_by_source(plan)

        # Fix 1: incident_time is a SINGLE timestamp derived from the
        # existing metric investigation's own data (see
        # utils/incident_window.py::derive_incident_time) - the bounded
        # window below is exactly incident_time +/- LOG_INCIDENT_WINDOW_
        # BEFORE/AFTER_MINUTES, never "earliest breach - buffer" through
        # "latest breach + buffer".
        window = resolve_analysis_window(raw_context)

        if resource_type == "EC2":
            raw_events, log_source, unavailable_reason, sources, pre_filtered_relevant = _fetch_ec2_events(
                resource_id, window, tokens, report, source_hints=gap["source_hints"], filters_by_source=filters_by_source
            )
        elif resource_type == "Load Balancer":
            raw_events, log_source, unavailable_reason, sources = _fetch_alb_events(
                resource_id, window, tokens, filters_by_source=filters_by_source
            )
            pre_filtered_relevant = False
        else:  # "Auto Scaling Group"
            raw_events, log_source, unavailable_reason, sources = _fetch_asg_events(
                resource_id, raw_context, window, tokens, source_hints=gap["source_hints"], filters_by_source=filters_by_source
            )
            pre_filtered_relevant = False

        window_dict = {
            "incident_time": window["incident_time"].isoformat() if window["incident_time"] else None,
            "start": window["start"].isoformat(),
            "end": window["end"].isoformat(),
            "confidence": window["confidence"],
        }

        if log_source == "unavailable":
            evidence_package = empty_evidence_package(resource_id, resource_type, "unavailable", unavailable_reason)
            evidence_package["requested_window"] = window_dict
        else:
            # Fix 2: the investigation plan's own filters_by_source terms
            # (evidence_to_check, per source type) are unioned with the
            # existing generic relevance detection here - never replacing
            # it, and never applied to a source they don't belong to
            # (each event was tagged above only with the source type
            # _classify_source_type could confidently resolve it to).
            evidence_package = build_evidence_package(
                resource_id=resource_id, resource_type=resource_type, log_source=log_source,
                requested_window=window_dict, analyzed_window=window_dict,
                raw_events=raw_events, report=report,
                additional_tokens_by_source=filters_by_source,
                pre_filtered_relevant=pre_filtered_relevant,
            )

        sanitized_package = LogSanitizer().sanitize(evidence_package)

        prompt = LogPromptBuilder().build_prompt(
            report=report, sanitized_evidence_package=sanitized_package,
            resource_id=resource_id, resource_type=resource_type, run_id=run_id,
            evidence_gap=gap, investigation_plan=plan, sources=sources,
        )

        started = time.monotonic()
        try:
            raw_response = LLMEngine().analyze(prompt)
        except Exception as exc:
            logger.error(f"Log Investigation Gemini call failed for investigation_id={investigation_id}: {exc}")
            raise LogInvestigationUnavailableError(
                "The log evidence was gathered, but the AI log analysis is temporarily "
                "unavailable. Please try again."
            ) from exc
        gemini_latency_seconds = time.monotonic() - started

        analysis = _parse_log_response(raw_response)
        # Additive only - utils/log_investigation_store.py needs no schema
        # change since analysis is already a free-form persisted dict.
        # established_by_investigation is deterministic (code-computed,
        # never Gemini-authored); evidence_gap is the same mechanical
        # assessment already threaded into the prompt above, surfaced here
        # too so the dashboard can show it without a second computation.
        analysis["established_by_investigation"] = _established_by_investigation(report)
        analysis["evidence_gap"] = gap

        log_investigation_store.save_result(
            investigation_id=investigation_id, run_id=run_id, resource_id=resource_id,
            resource_type=resource_type, report_reference=str(report_path), context_reference=str(context_path),
            evidence_package=sanitized_package, analysis=analysis,
            investigation_plan=plan, sources=sources, incident_window=window_dict,
        )

        logger.info(
            f"log_investigation investigation_id={investigation_id} log_source={log_source} "
            f"total_events={evidence_package.get('total_events')} relevant_events={evidence_package.get('relevant_events')} "
            f"gemini_latency_seconds={gemini_latency_seconds:.2f} response_parsed={analysis['parsed']} "
            f"materially_changes_rca={analysis['materially_changes_rca']}"
        )

        return {
            "investigation_id": investigation_id,
            "resource_id": resource_id,
            "resource_type": resource_type,
            "investigation_plan": plan,
            "sources": sources,
            "incident_window": window_dict,
            "evidence_package": sanitized_package,
            "analysis": analysis,
        }

    def get_results(self, investigation_id: str) -> Dict[str, Any]:
        _split_investigation_id(investigation_id)  # validates shape; raises if malformed
        result = log_investigation_store.load_result(investigation_id)
        if result is None:
            return {"investigation_id": investigation_id, "investigated": False}
        return {"investigation_id": investigation_id, "investigated": True, **result}

    # ------------------------------------------------------------------
    # Async job wrapper (issue #8) - see __init__'s comment on self._jobs.
    # investigate() itself is completely unchanged; this only moves WHERE
    # it runs. Mirrors api/follow_up_manager.py's start_ask() exactly.
    # ------------------------------------------------------------------

    def start_investigate(self, investigation_id: str) -> Dict[str, Any]:
        job_id = str(uuid.uuid4())
        with self._jobs_lock:
            self._jobs[job_id] = {
                "job_id": job_id, "status": "QUEUED", "result": None,
                "error": None, "error_status": None,
            }

        thread = threading.Thread(
            target=self._run_investigate_job, args=(job_id, investigation_id), daemon=True
        )
        thread.start()
        return {"job_id": job_id, "status": "QUEUED"}

    def _run_investigate_job(self, job_id: str, investigation_id: str) -> None:
        with self._jobs_lock:
            self._jobs[job_id]["status"] = "RUNNING"

        # Maps each error to the same HTTP status api/app.py's own
        # (now-unused-for-this-path) exception handlers used to map it
        # to, including the bare 502 "AWS failure" fallback.
        try:
            result = self.investigate(investigation_id)
        except LogInvestigationNotFoundError as exc:
            self._fail_job(job_id, 404, str(exc))
            return
        except LogInvestigationSupersededError as exc:
            self._fail_job(job_id, 409, str(exc))
            return
        except LogInvestigationUnsupportedResourceError as exc:
            self._fail_job(job_id, 400, str(exc))
            return
        except LogInvestigationWindowTooOldError as exc:
            self._fail_job(job_id, 400, str(exc))
            return
        except LogInvestigationUnavailableError as exc:
            self._fail_job(job_id, 503, str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - a job must never stay stuck RUNNING
            logger.error(f"Unexpected error in log investigation job {job_id} for {investigation_id}")
            logger.exception(exc)
            self._fail_job(job_id, 502, f"Log investigation failed: {exc}")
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
