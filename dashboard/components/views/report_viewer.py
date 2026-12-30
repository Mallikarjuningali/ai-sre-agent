"""Report Viewer — the dedicated place to review a completed investigation.

Reached only via a link/button (Execution History's "Open Report →", or the
launcher's own "View Full Report →" on completion) - never a persistent
sidebar item, since a report only makes sense in the context of a specific
run_id. Investigation (investigation.py) stays focused on launching runs and
showing live progress; this page is where the *result* actually lives.
"""
from __future__ import annotations

import html

import streamlit as st

from services import FollowUpActionError, LogInvestigationActionError, RemediationActionError

from ..badges import new_badge, severity_badge, status_badge
from ..cards import card, card_title, empty_state
from ..formatting import format_datetime, format_duration, format_number
from ..topbar import page_header

_SEVERITY_RANK = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1}
_RUN_ID_KEY = "report_viewer_run_id"
_EXPANDED_KEY = "report_viewer_expanded_id"
_FOLLOW_UP_ERROR_KEY = "report_viewer_follow_up_error"
_LOG_INVESTIGATION_ERROR_KEY = "report_viewer_log_investigation_error"
_LOG_INVESTIGATION_SUPPORTED_TYPES = ("EC2 Instance", "Load Balancer", "Auto Scaling Group")
_REMEDIATION_ERROR_KEY = "report_viewer_remediation_error"
# Only EC2/ASG have a meaningful target for the 4 fixed remediation
# actions (see api/remediation_manager.py's own _SUPPORTED_RESOURCE_TYPES) -
# a Load Balancer is deliberately excluded here too, unlike Log
# Investigation above which does support it as a log SOURCE.
_REMEDIATION_SUPPORTED_TYPES = ("EC2 Instance", "Auto Scaling Group")
_REMEDIATION_ACTION_LABELS = {
    "restart_service": "Restart service",
    "reboot_instance": "Reboot instance",
    "scale_asg": "Scale Auto Scaling Group",
    "clear_disk_space": "Clear disk space",
}

# Async job tracking (issue #8) - "Ask"/"Investigate Logs" used to block
# the whole Streamlit session inside st.spinner() for the full ~60s/90s
# Gemini call. Now they start a backend job and return immediately; the
# job_id lives here in session_state, and a @st.fragment(run_every=2)
# polls it every couple seconds without blocking anything else on the
# page - mirrors investigation_launcher.py's own _SESSION_KEY/
# _progress_fragment pattern, applied per follow-up-question/
# log-investigation instead of per investigation run.
_FOLLOW_UP_JOB_KEY = "report_viewer_follow_up_job"
_LOG_INVESTIGATION_JOB_KEY = "report_viewer_log_investigation_job"
_REMEDIATION_PROPOSE_JOB_KEY = "report_viewer_remediation_propose_job"
_REMEDIATION_APPROVE_JOB_KEY = "report_viewer_remediation_approve_job"


def render(services, config) -> None:
    run_id = _resolve_run_id()

    st.markdown(
        '<a href="?page=history" target="_self" class="ao-link-btn">← Back to Execution History</a>',
        unsafe_allow_html=True,
    )
    st.markdown("<div style='height:0.6rem'></div>", unsafe_allow_html=True)

    if not run_id:
        page_header("Investigation Report", "No investigation selected")
        with card():
            empty_state(
                "No report selected",
                "Open a report from Execution History, or launch a new investigation",
                "📄",
            )
        return

    execution = services.history.get_execution(run_id)
    reports = services.report.get_reports_for_run(run_id)

    page_header("Investigation Report", f"Run {run_id}")

    _render_overview_card(run_id, execution, reports)

    st.markdown("<div style='height:1.1rem'></div>", unsafe_allow_html=True)

    st.markdown(
        """
        <div class="ao-section-header">
          <div class="ao-section-header-title">Investigated Resources</div>
          <div class="ao-section-header-subtitle">Each resource's AI root cause analysis, reviewed independently.</div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    if not reports:
        with card():
            empty_state("No AI report for this run", "The backend hasn't published a report for this run yet", "🤖")
        return

    sorted_reports = sorted(
        reports, key=lambda r: _SEVERITY_RANK.get(str(r.get("severity", "")).upper(), 0), reverse=True
    )

    expanded_id = st.session_state.get(_EXPANDED_KEY)

    for report in sorted_reports:
        report_key = report.get("report_id") or report.get("instance_id") or "resource"
        is_expanded = expanded_id == report_key

        _render_resource_card(report, report_key, is_expanded)

        if is_expanded:
            st.markdown("<div style='height:0.7rem'></div>", unsafe_allow_html=True)
            _render_resource_overview_card(report)
            _render_ai_investigation_card(report)
            _render_root_cause_card(report)
            col_evidence, col_recommendations = st.columns(2)
            with col_evidence:
                _render_evidence_card(report)
            with col_recommendations:
                _render_recommendations_card(report)
            col_telemetry, col_confidence = st.columns([1.4, 1])
            with col_telemetry:
                _render_telemetry_card(report)
            with col_confidence:
                _render_confidence_card(report)

            st.markdown("<div style='height:0.9rem'></div>", unsafe_allow_html=True)
            _render_log_investigation_card(services, run_id, report, report_key)

            st.markdown("<div style='height:0.9rem'></div>", unsafe_allow_html=True)
            _render_remediation_card(services, run_id, report, report_key)

            st.markdown("<div style='height:0.9rem'></div>", unsafe_allow_html=True)
            _render_follow_up_card(services, run_id, report, report_key)

        st.markdown("<div style='height:0.9rem'></div>", unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Run resolution - durable across this page's own reruns (e.g. toggling
# "View Details"), unlike a plain single-use pop of preselected_run_id.
# ---------------------------------------------------------------------------

def _resolve_run_id() -> str | None:
    incoming = st.session_state.pop("preselected_run_id", None)
    if incoming:
        st.session_state[_RUN_ID_KEY] = incoming
        st.session_state.pop(_EXPANDED_KEY, None)
    return st.session_state.get(_RUN_ID_KEY)


# ---------------------------------------------------------------------------
# Execution overview
# ---------------------------------------------------------------------------

def _render_overview_card(run_id: str, execution: dict | None, reports: list[dict]) -> None:
    execution = execution or {}
    with card():
        card_title("Execution Overview")

        row1 = st.columns(4)
        row1_fields = [
            ("Run ID", run_id),
            ("Status", None),
            ("Duration", format_duration(execution.get("execution_time"))),
            ("Started At", format_datetime(execution.get("start_time"))),
        ]
        for col, (label, value) in zip(row1, row1_fields):
            with col:
                st.markdown(f'<div class="ao-kpi-label">{label}</div>', unsafe_allow_html=True)
                if label == "Status":
                    status = execution.get("status")
                    st.markdown(status_badge(status) if status else "—", unsafe_allow_html=True)
                elif label == "Run ID":
                    st.markdown(f'<span class="ao-mono" style="font-size:13px;">{html.escape(str(value))}</span>', unsafe_allow_html=True)
                else:
                    st.markdown(f'<div style="font-size:14px; font-weight:600; margin-top:2px;">{html.escape(str(value))}</div>', unsafe_allow_html=True)

        st.markdown("<div style='height:0.8rem'></div>", unsafe_allow_html=True)

        row2 = st.columns(4)
        row2_fields = [
            ("Finished At", format_datetime(execution.get("finished_at"))),
            ("Resources Analyzed", format_number(execution.get("resources_analyzed", len(reports)))),
            ("Resources Skipped", format_number(execution.get("resources_skipped", 0))),
            ("Reports Generated", format_number(execution.get("reports_generated", len(reports)))),
        ]
        for col, (label, value) in zip(row2, row2_fields):
            with col:
                st.markdown(f'<div class="ao-kpi-label">{label}</div>', unsafe_allow_html=True)
                st.markdown(f'<div style="font-size:14px; font-weight:600; margin-top:2px;">{html.escape(str(value))}</div>', unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Compact per-resource card
# ---------------------------------------------------------------------------

def _truncate(text: str | None, length: int = 160) -> str:
    text = text or "No summary available."
    return text if len(text) <= length else text[: length - 1].rstrip() + "…"


def _render_resource_card(report: dict, report_key: str, is_expanded: bool) -> None:
    with card(key=f"resource_card_{report_key}"):
        col_info, col_action = st.columns([4, 1])
        with col_info:
            badge_html = severity_badge(report.get("severity", ""))
            if report.get("is_new"):
                badge_html += new_badge("NEW")
            elif report.get("severity_changed_from"):
                badge_html += new_badge("WORSE")
            st.markdown(
                f"""
                <div style="display:flex; align-items:center; gap:10px; margin-bottom:4px;">
                  <span style="font-size:14.5px; font-weight:700; color:var(--text-primary);">{html.escape(str(report.get("instance_id", "—")))}</span>
                  {badge_html}
                </div>
                <div style="font-size:12px; color:var(--text-muted); margin-bottom:6px;">{html.escape(str(report.get("resource_type", "EC2 Instance")))}</div>
                <div style="font-size:13px; color:var(--text-secondary); line-height:1.45;">{html.escape(_truncate(report.get("summary")))}</div>
                """,
                unsafe_allow_html=True,
            )
        with col_action:
            st.markdown("<div style='height:0.3rem'></div>", unsafe_allow_html=True)
            label = "Hide Details" if is_expanded else "View Details"
            if st.button(label, key=f"toggle_{report_key}", width="stretch"):
                st.session_state[_EXPANDED_KEY] = None if is_expanded else report_key
                st.rerun()


# ---------------------------------------------------------------------------
# Expanded detail cards - each clearly separated, no continuous scroll block
# ---------------------------------------------------------------------------

def _render_resource_overview_card(report: dict) -> None:
    with card():
        card_title("Overview")
        cols = st.columns(4)
        fields = [
            ("Resource ID", report.get("instance_id", "—")),
            ("Resource Type", report.get("resource_type", "—")),
            ("Detected At", format_datetime(report.get("detected_at"))),
            ("Severity", None),
        ]
        for col, (label, value) in zip(cols, fields):
            with col:
                st.markdown(f'<div class="ao-kpi-label">{label}</div>', unsafe_allow_html=True)
                if label == "Severity":
                    st.markdown(severity_badge(report.get("severity", "")), unsafe_allow_html=True)
                elif label == "Resource ID":
                    st.markdown(f'<span class="ao-mono" style="font-size:13px;">{html.escape(str(value))}</span>', unsafe_allow_html=True)
                else:
                    st.markdown(f'<div style="font-size:14px; font-weight:600; margin-top:2px;">{html.escape(str(value))}</div>', unsafe_allow_html=True)
    st.markdown("<div style='height:0.9rem'></div>", unsafe_allow_html=True)


def _render_ai_investigation_card(report: dict) -> None:
    with card():
        card_title("AI Investigation")
        badge_html = severity_badge(report.get("severity", ""))
        if report.get("is_new"):
            badge_html += new_badge("NEW")
        elif report.get("severity_changed_from"):
            badge_html += new_badge("WORSE")
        st.markdown(
            f"""
            <div style="display:flex; align-items:center; gap:10px; margin-bottom:0.6rem;">
              {badge_html}
              <span class="ao-mono" style="font-size:12.5px; color:var(--text-secondary);">{html.escape(str(report.get("instance_id", "—")))}</span>
            </div>
            <div style="font-size:14px; color:var(--text-primary); line-height:1.5;">{html.escape(str(report.get("summary", "No summary available.")))}</div>
            """,
            unsafe_allow_html=True,
        )
    st.markdown("<div style='height:0.9rem'></div>", unsafe_allow_html=True)


def _render_root_cause_card(report: dict) -> None:
    with card():
        card_title("Root Cause")
        root_cause = report.get("root_cause")
        if root_cause:
            st.markdown(
                f"""
                <div style="background:var(--red-soft); border:1px solid rgba(239,68,68,0.3); border-radius:var(--radius-sm);
                            padding:0.9rem 1.1rem; font-size:14px; color:var(--text-primary); line-height:1.5;">
                  {html.escape(str(root_cause))}
                </div>
                """,
                unsafe_allow_html=True,
            )
        else:
            empty_state("Root cause not yet determined", "Gemini AI analysis is still in progress or unavailable", "🧩")
    st.markdown("<div style='height:0.9rem'></div>", unsafe_allow_html=True)


def _render_evidence_card(report: dict) -> None:
    with card():
        card_title("Evidence")
        evidence = report.get("evidence") or []
        if evidence:
            items_html = "".join(
                f'<div style="display:flex; gap:9px; padding:0.5rem 0; border-bottom:1px solid var(--border-subtle);">'
                f'<span style="color:var(--text-muted); font-size:12px; margin-top:2px;">▸</span>'
                f'<span style="font-size:13.5px; color:var(--text-primary); line-height:1.45;">{html.escape(str(e))}</span></div>'
                for e in evidence
            )
            st.markdown(items_html, unsafe_allow_html=True)
        else:
            empty_state("No evidence collected", "", "📄")


def _render_recommendations_card(report: dict) -> None:
    with card():
        card_title("Recommendations")
        recommendations = report.get("recommendations") or []
        if recommendations:
            items_html = "".join(
                f'<div style="display:flex; gap:9px; padding:0.5rem 0; border-bottom:1px solid var(--border-subtle);">'
                f'<span style="color:var(--green); font-size:13px; margin-top:2px;">✓</span>'
                f'<span style="font-size:13.5px; color:var(--text-primary); line-height:1.45;">{html.escape(str(r))}</span></div>'
                for r in recommendations
            )
            st.markdown(items_html, unsafe_allow_html=True)
        else:
            empty_state("No recommendations yet", "", "💡")


def _metric_text(value, suffix: str = "%") -> str:
    if value is None:
        return "—"
    if isinstance(value, (int, float)):
        return f"{value}{suffix}"
    return str(value)


def _render_kpi_row(cols, fields) -> None:
    for col, (label, value) in zip(cols, fields):
        with col:
            st.markdown(f'<div class="ao-kpi-label">{label}</div>', unsafe_allow_html=True)
            st.markdown(f'<div style="font-size:14px; font-weight:600; margin-top:2px;">{html.escape(str(value))}</div>', unsafe_allow_html=True)


def _render_telemetry_card(report: dict) -> None:
    with card():
        card_title("Telemetry")
        telemetry = report.get("telemetry")
        if not telemetry:
            empty_state("No telemetry captured", "This report predates telemetry tracking, or the underlying data was unavailable", "📉")
            return

        # report["resource_type"] here is already the *labeled* value
        # dashboard_export.py's label_resource_type() produces - "EC2
        # Instance" for EC2 (not "EC2"), "Load Balancer" and "Auto Scaling
        # Group" pass through unchanged - matching utils/dashboard_export.py's
        # build_telemetry() field shapes for each type exactly.
        resource_type = report.get("resource_type")

        if resource_type == "Load Balancer":
            _render_load_balancer_telemetry(telemetry)
        elif resource_type == "Auto Scaling Group":
            _render_auto_scaling_group_telemetry(telemetry)
        else:
            _render_ec2_telemetry(telemetry)


def _render_ec2_telemetry(telemetry: dict) -> None:
    row1 = st.columns(4)
    row1_fields = [
        ("State", str(telemetry.get("state") or "—").title()),
        ("CPU", _metric_text(telemetry.get("cpu"))),
        ("Memory", _metric_text(telemetry.get("memory"))),
        ("Disk", _metric_text(telemetry.get("disk"))),
    ]
    _render_kpi_row(row1, row1_fields)

    st.markdown("<div style='height:0.7rem'></div>", unsafe_allow_html=True)

    row2 = st.columns(3)
    row2_fields = [
        ("Network In", format_number(telemetry.get("network_in"))),
        ("Network Out", format_number(telemetry.get("network_out"))),
        ("Status Check", telemetry.get("status_check") or "—"),
    ]
    _render_kpi_row(row2, row2_fields)


def _render_load_balancer_telemetry(telemetry: dict) -> None:
    row1 = st.columns(3)
    row1_fields = [
        ("Request Count", format_number(telemetry.get("request_count"))),
        ("Target Response Time", _metric_text(telemetry.get("target_response_time"), suffix="s")),
        ("Healthy Targets", format_number(telemetry.get("healthy_targets"))),
    ]
    _render_kpi_row(row1, row1_fields)

    st.markdown("<div style='height:0.7rem'></div>", unsafe_allow_html=True)

    row2 = st.columns(3)
    row2_fields = [
        ("Unhealthy Targets", format_number(telemetry.get("unhealthy_targets"))),
        ("HTTP 4XX", format_number(telemetry.get("http_4xx"))),
        ("HTTP 5XX", format_number(telemetry.get("http_5xx"))),
    ]
    _render_kpi_row(row2, row2_fields)


def _render_auto_scaling_group_telemetry(telemetry: dict) -> None:
    row1 = st.columns(4)
    row1_fields = [
        ("Desired Capacity", format_number(telemetry.get("desired_capacity"))),
        ("In Service", format_number(telemetry.get("in_service_instances"))),
        ("Pending", format_number(telemetry.get("pending_instances"))),
        ("Standby", format_number(telemetry.get("standby_instances"))),
    ]
    _render_kpi_row(row1, row1_fields)

    scaling_activities = telemetry.get("scaling_activities") or []
    if scaling_activities:
        st.markdown("<div style='height:0.9rem'></div>", unsafe_allow_html=True)
        st.markdown('<div class="ao-kpi-label" style="margin-bottom:0.4rem;">Recent Scaling Activities</div>', unsafe_allow_html=True)
        items_html = "".join(
            f'<div style="display:flex; gap:9px; padding:0.4rem 0; border-bottom:1px solid var(--border-subtle);">'
            f'<span style="color:var(--text-muted); font-size:12px; margin-top:2px;">▸</span>'
            f'<span style="font-size:13px; color:var(--text-primary); line-height:1.45;">'
            f'<strong>{html.escape(str(activity.get("status") or "—"))}</strong> — {html.escape(str(activity.get("description") or "No description"))}</span></div>'
            for activity in scaling_activities[:5]
        )
        st.markdown(items_html, unsafe_allow_html=True)


def _render_confidence_card(report: dict) -> None:
    with card():
        card_title("Confidence")
        confidence = report.get("ai_confidence")
        if confidence is None:
            empty_state("No confidence score", "Gemini didn't return a confidence value for this report", "🎯")
            return
        pct = min(max(float(confidence), 0.0), 1.0)
        st.markdown(
            f'<div style="font-size:28px; font-weight:700; color:var(--text-primary); margin-bottom:0.6rem;">{pct * 100:.0f}%</div>',
            unsafe_allow_html=True,
        )
        st.progress(pct)


# ---------------------------------------------------------------------------
# Optional Log Investigation - "🔍 Investigate Logs". Explicitly user-
# triggered only; no log is ever collected just by viewing this report -
# see api/log_investigation_manager.py for the backend. This section only
# renders what the backend actually returns; the original RCA above is
# never modified by anything in this section - a materially-changing
# result is shown as a clearly separate "Additional/Updated RCA" block,
# never substituted into the Root Cause card above.
# ---------------------------------------------------------------------------

_LOG_ANALYSIS_LABELS = {
    "cloudwatch_logs": "CloudWatch Logs",
    "alb_access_logs": "ALB Access Logs (S3)",
    "asg_scaling_activities": "Scaling Activities",
}


def _log_investigation_id_for(run_id: str, report: dict) -> str | None:
    resource_type = report.get("resource_type")
    if resource_type not in _LOG_INVESTIGATION_SUPPORTED_TYPES:
        return None
    return _investigation_id_for(run_id, report)


def _render_log_pattern_row(pattern: dict) -> None:
    examples = pattern.get("examples") or []
    example_html = ""
    if examples:
        example_html = (
            '<div style="font-size:12px; color:var(--text-muted); margin-top:2px; font-family:monospace;">'
            f'{html.escape(str(examples[0]))}</div>'
        )
    st.markdown(
        f"""
        <div style="padding:0.5rem 0; border-bottom:1px solid var(--border-subtle);">
          <div style="display:flex; justify-content:space-between; align-items:baseline; gap:8px;">
            <span style="font-size:13px; color:var(--text-primary); font-family:monospace;">{html.escape(str(pattern.get("pattern") or "—"))}</span>
            <span style="font-size:12.5px; font-weight:700; color:var(--text-secondary); white-space:nowrap;">{html.escape(str(pattern.get("count", 0)))}</span>
          </div>
          {example_html}
        </div>
        """,
        unsafe_allow_html=True,
    )


def _render_log_timeline_row(entry: dict) -> None:
    st.markdown(
        f"""
        <div style="display:flex; gap:9px; padding:0.3rem 0; border-bottom:1px solid var(--border-subtle);">
          <span style="color:var(--text-muted); font-size:12px; font-family:monospace; white-space:nowrap;">{html.escape(str(entry.get("timestamp") or "—"))}</span>
          <span style="font-size:13px; color:var(--text-primary);">{html.escape(str(entry.get("description") or ""))}</span>
        </div>
        """,
        unsafe_allow_html=True,
    )


def _render_evidence_gap_note(analysis: dict) -> None:
    """Additive, informational only - never gates whether logs were
    collected (that already happened by the time this renders). Shows WHY
    this log source was fetched, per the evidence-gap assessment computed
    mechanically from the existing RCA's own text (see
    context/evidence_gap.py) - not present on older, pre-evidence-gap
    persisted results, so this renders nothing rather than guessing."""
    gap = analysis.get("evidence_gap")
    if not gap:
        return
    if gap.get("gap_detected") and gap.get("categories"):
        categories_label = ", ".join(c.replace("_", " ") for c in gap["categories"])
        st.caption(f"🧭 Evidence gap identified by the existing RCA: **{categories_label}** evidence prioritized")
    else:
        st.caption("🧭 The existing RCA did not identify a specific evidence gap - logs were gathered at your request")


def _render_investigation_plan_block(investigation_plan: dict) -> None:
    """Shows WHY logs were requested and WHAT was deemed relevant, before
    any source/results data - additive only, renders nothing for older
    persisted results that predate this field."""
    if not investigation_plan:
        return
    components = investigation_plan.get("components") or []
    st.markdown(
        f'<div style="font-size:12.5px; color:var(--text-secondary); margin-bottom:0.5rem;">{html.escape(str(investigation_plan.get("reason") or ""))}</div>',
        unsafe_allow_html=True,
    )
    if components:
        st.markdown('<div class="ao-kpi-label" style="margin-bottom:0.3rem;">Investigation Plan</div>', unsafe_allow_html=True)
        for component in components:
            evidence_terms = ", ".join(component.get("evidence_to_check") or [])
            log_sources = ", ".join(component.get("log_sources") or [])
            st.markdown(
                f"""
                <div style="padding:0.4rem 0; border-bottom:1px solid var(--border-subtle);">
                  <div style="font-size:13px; font-weight:600; color:var(--text-primary);">{html.escape(str(component.get("component", "")).replace("_", " ").title())}</div>
                  <div style="font-size:12px; color:var(--text-muted); margin-top:1px;">Logs checked: {html.escape(log_sources) or "—"}</div>
                  <div style="font-size:12px; color:var(--text-muted);">Evidence checked for: {html.escape(evidence_terms) or "—"}</div>
                </div>
                """,
                unsafe_allow_html=True,
            )
        st.markdown("<div style='height:0.4rem'></div>", unsafe_allow_html=True)


_SOURCE_STATUS_LABELS = {
    "available": ("✓", "Available"),
    "unavailable": ("🚫", "Unavailable"),
    "not_configured": ("🟡", "Not Configured"),
    "not_discoverable": ("🚫", "Not Discoverable"),
}


def _render_sources_checked_table(sources) -> None:
    """Replaces a single flat source/total/relevant row with a per-source
    breakdown - required so a resource with multiple relevant sources (or
    one that was never discoverable) is never collapsed into one
    misleading number. Additive only - renders nothing for older
    persisted results that predate this field (those still show the
    single source/total/relevant row in the caller)."""
    if not sources:
        return
    st.markdown('<div class="ao-kpi-label" style="margin-bottom:0.3rem;">Sources Checked</div>', unsafe_allow_html=True)
    for source in sources:
        icon, label = _SOURCE_STATUS_LABELS.get(source.get("status"), ("—", source.get("status") or "Unknown"))
        name = source.get("name") or "—"
        st.markdown(
            f"""
            <div style="display:flex; justify-content:space-between; align-items:center; gap:12px;
                        padding:0.4rem 0; border-bottom:1px solid var(--border-subtle);">
              <div>
                <span style="font-size:13px; font-weight:600; color:var(--text-primary);">{html.escape(str(icon))} {html.escape(str(name))}</span>
                <span style="font-size:11.5px; color:var(--text-muted); margin-left:6px;">{html.escape(str(label))}</span>
              </div>
              <div style="font-size:12.5px; color:var(--text-secondary); white-space:nowrap;">
                {format_number(source.get("events_found", 0))} events &middot; {format_number(source.get("relevant_events", 0))} relevant
              </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
    st.markdown("<div style='height:0.4rem'></div>", unsafe_allow_html=True)


def _render_correlation_block(correlation: dict) -> None:
    """Additive - explicit "supports/contradicts/new finding/inconclusive"
    indicator, distinct from the "Additional/Updated RCA" block below (that
    one only appears when materially_changes_rca is true; this renders
    whenever Gemini returned a correlation judgment at all)."""
    if not correlation:
        return
    supports = correlation.get("supports_existing_rca")
    contradicts = correlation.get("contradicts_existing_rca")
    new_findings = correlation.get("new_findings") or []

    if contradicts:
        icon, label, color = "⚠", "Contradicts existing RCA", "rgba(239,68,68,0.12)"
    elif supports:
        icon, label, color = "✓", "Supports existing RCA", "rgba(34,197,94,0.12)"
    elif new_findings:
        icon, label, color = "➕", "New finding", "rgba(59,130,246,0.12)"
    else:
        icon, label, color = "•", "No additional evidence either way", "var(--bg-elevated)"

    reasoning = correlation.get("reasoning") or ""
    st.markdown(
        f"""
        <div style="margin-top:0.5rem; padding:0.5rem 0.8rem; background:{color}; border-radius:var(--radius-sm);">
          <span style="font-size:12.5px; font-weight:700; color:var(--text-primary);">{icon} {label}</span>
          {f'<div style="font-size:12.5px; color:var(--text-secondary); margin-top:2px;">{html.escape(reasoning)}</div>' if reasoning else ""}
        </div>
        """,
        unsafe_allow_html=True,
    )


def _render_log_evidence_results(evidence_package: dict, analysis: dict, investigation_plan: dict = None, sources=None) -> None:
    log_source = evidence_package.get("log_source")

    _render_investigation_plan_block(investigation_plan)

    if log_source == "unavailable" or not log_source:
        reason = (evidence_package.get("limitations") or ["Logs unavailable for this resource."])[0]
        empty_state("Logs unavailable for this resource", reason, "🚫")
        _render_sources_checked_table(sources)
        _render_evidence_gap_note(analysis)
        # Gemini was still asked to combine this with the existing RCA -
        # show its honest summary (e.g. "analysis is based solely on the
        # existing RCA") rather than stopping here.
        if analysis.get("log_analysis_summary"):
            st.markdown("<div style='height:0.6rem'></div>", unsafe_allow_html=True)
            st.markdown(
                f'<div style="font-size:13.5px; color:var(--text-secondary); line-height:1.5;">{html.escape(str(analysis["log_analysis_summary"]))}</div>',
                unsafe_allow_html=True,
            )
        return

    total_events = evidence_package.get("total_events", 0)
    relevant_events = evidence_package.get("relevant_events", 0)
    source_label = _LOG_ANALYSIS_LABELS.get(log_source, log_source)

    st.markdown(
        f"""
        <div style="display:flex; gap:18px; margin-bottom:0.7rem; flex-wrap:wrap;">
          <div><div class="ao-kpi-label">Source</div><div style="font-size:13.5px; font-weight:600;">{html.escape(str(source_label))}</div></div>
          <div><div class="ao-kpi-label">Total Events</div><div style="font-size:13.5px; font-weight:600;">{format_number(total_events)}</div></div>
          <div><div class="ao-kpi-label">Relevant Events</div><div style="font-size:13.5px; font-weight:600;">{format_number(relevant_events)}</div></div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    _render_sources_checked_table(sources)
    _render_evidence_gap_note(analysis)

    limitations = evidence_package.get("limitations") or []
    for limitation in limitations:
        st.caption(f"ℹ️ {limitation}")

    source_names = ", ".join(s.get("name") or "the checked source" for s in (sources or []) if s.get("status") == "available")

    patterns = evidence_package.get("patterns") or []
    if patterns:
        st.markdown('<div class="ao-kpi-label" style="margin:0.5rem 0 0.2rem;">Top Patterns</div>', unsafe_allow_html=True)
        for pattern in patterns[:5]:
            _render_log_pattern_row(pattern)
    elif relevant_events == 0:
        st.markdown("<div style='height:0.3rem'></div>", unsafe_allow_html=True)
        if source_names:
            st.info(f"No relevant events were found in {source_names} during the investigated incident window.")
        else:
            st.info("No relevant log evidence was found in the analyzed window.")

    timeline = evidence_package.get("timeline") or []
    if timeline:
        st.markdown('<div class="ao-kpi-label" style="margin:0.7rem 0 0.2rem;">Timeline</div>', unsafe_allow_html=True)
        for entry in timeline:
            _render_log_timeline_row(entry)

    st.markdown("<div style='height:0.7rem'></div>", unsafe_allow_html=True)
    st.markdown('<div class="ao-kpi-label" style="margin-bottom:0.3rem;">AI Log Analysis</div>', unsafe_allow_html=True)
    st.markdown(
        f'<div style="font-size:13.5px; color:var(--text-primary); line-height:1.5;">{html.escape(str(analysis.get("log_analysis_summary") or "—"))}</div>',
        unsafe_allow_html=True,
    )

    established_by_logs = analysis.get("established_by_logs")
    if established_by_logs:
        st.markdown(
            f"""
            <div style="margin-top:0.6rem; padding:0.6rem 0.8rem; background:var(--bg-elevated);
                        border-radius:var(--radius-sm); border:1px solid var(--border-subtle);">
              <div style="font-size:11px; font-weight:700; letter-spacing:0.05em; color:var(--text-muted); margin-bottom:2px;">
                WHAT THE LOGS ESTABLISH
              </div>
              <div style="font-size:13px; color:var(--text-primary); line-height:1.5;">{html.escape(str(established_by_logs))}</div>
            </div>
            """,
            unsafe_allow_html=True,
        )

    uncertainty = analysis.get("uncertainty") or []
    if uncertainty:
        items = "".join(f'<div style="font-size:12px; color:var(--text-muted); padding:0.15rem 0;">⚠ {html.escape(str(u))}</div>' for u in uncertainty)
        st.markdown(f'<div style="margin-top:0.4rem;">{items}</div>', unsafe_allow_html=True)

    _render_correlation_block(analysis.get("correlation"))

    if analysis.get("materially_changes_rca"):
        st.markdown("<div style='height:0.8rem'></div>", unsafe_allow_html=True)
        updated_confidence = analysis.get("updated_confidence")
        confidence_html = _confidence_badge(str(updated_confidence)) if updated_confidence else ""
        st.markdown(
            f"""
            <div style="background:var(--amber-soft, rgba(245,158,11,0.1)); border:1px solid rgba(245,158,11,0.3);
                        border-radius:var(--radius-sm); padding:0.9rem 1.1rem;">
              <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:0.4rem;">
                <span style="font-size:11px; font-weight:700; letter-spacing:0.05em; color:var(--text-muted);">ADDITIONAL / UPDATED RCA</span>
                {confidence_html}
              </div>
              <div style="font-size:14px; color:var(--text-primary); line-height:1.5;">{html.escape(str(analysis.get("updated_root_cause") or "—"))}</div>
            </div>
            """,
            unsafe_allow_html=True,
        )


def _render_log_investigation_card(services, run_id: str, report: dict, report_key: str) -> None:
    investigation_id = _log_investigation_id_for(run_id, report)

    with card():
        card_title("Investigate Logs", "Optional supplementary log evidence for this investigation")

        if not investigation_id:
            empty_state(
                "Log investigation isn't available for this report",
                "Only EC2, Load Balancer, and Auto Scaling Group resources support log investigation.",
                "🔍",
            )
            return

        error = st.session_state.pop(f"{_LOG_INVESTIGATION_ERROR_KEY}_{report_key}", None)
        if error:
            st.error(error)

        job_key = f"{_LOG_INVESTIGATION_JOB_KEY}_{report_key}"
        if st.session_state.get(job_key):
            # A job is already in flight for this card - poll it instead
            # of showing stale results/the button underneath it.
            _log_investigation_pending_fragment(services, report_key, job_key)
            return

        try:
            results = services.log_investigation.get_results(investigation_id)
        except LogInvestigationActionError as exc:
            st.info(str(exc))
            results = {"investigated": False}

        if results.get("investigated"):
            _render_log_evidence_results(
                results.get("evidence_package") or {}, results.get("analysis") or {},
                investigation_plan=results.get("investigation_plan"), sources=results.get("sources"),
            )
            st.markdown("<div style='height:0.6rem'></div>", unsafe_allow_html=True)
            button_label = "Re-investigate Logs"
        else:
            st.markdown(
                '<div style="font-size:13px; color:var(--text-secondary); margin-bottom:0.6rem; line-height:1.5;">'
                "Additional evidence may be available from logs. This fetches a bounded window of this "
                "resource's real log/event source, reduces it locally, and asks Gemini whether it changes "
                "the existing RCA - no logs are collected until you click below."
                "</div>",
                unsafe_allow_html=True,
            )
            button_label = "🔍 Investigate Logs"

        if st.button(button_label, key=f"log_investigation_button_{report_key}", type="primary"):
            _start_log_investigation(services, investigation_id, report_key, job_key)


def _start_log_investigation(services, investigation_id: str, report_key: str, job_key: str) -> None:
    try:
        started = services.log_investigation.start_investigate(investigation_id)
    except LogInvestigationActionError as exc:
        st.session_state[f"{_LOG_INVESTIGATION_ERROR_KEY}_{report_key}"] = str(exc)
        st.rerun()
        return

    st.session_state[job_key] = {"job_id": started.get("job_id"), "investigation_id": investigation_id}
    st.rerun()


@st.fragment(run_every=2)
def _log_investigation_pending_fragment(services, report_key: str, job_key: str) -> None:
    job_info = st.session_state.get(job_key)
    if not job_info:
        return

    try:
        status = services.log_investigation.get_job_status(job_info["investigation_id"], job_info["job_id"])
    except LogInvestigationActionError:
        st.caption("🔍 Fetching bounded log evidence and asking AegisOps to analyze it… reconnecting to backend status feed…")
        return

    if status is None:
        # job_id unknown to the backend (e.g. it restarted mid-run) -
        # surface as a clear failure instead of polling forever.
        st.session_state.pop(job_key, None)
        st.session_state[f"{_LOG_INVESTIGATION_ERROR_KEY}_{report_key}"] = (
            "Lost track of this log investigation (the backend may have restarted). Please try again."
        )
        st.rerun()
        return

    job_status = status.get("status")

    if job_status in ("QUEUED", "RUNNING"):
        st.caption("🔍 Fetching bounded log evidence and asking AegisOps to analyze it… this can take a couple of minutes.")
        return

    if job_status == "FAILED":
        st.session_state.pop(job_key, None)
        st.session_state[f"{_LOG_INVESTIGATION_ERROR_KEY}_{report_key}"] = (
            status.get("error") or "Log investigation failed."
        )
        st.rerun()
        return

    # COMPLETED - the result is already persisted server-side (investigate()
    # itself saved it); drop the job and let the normal render path above
    # pick it up via get_results() on the next rerun, exactly as before.
    st.session_state.pop(job_key, None)
    st.rerun()


# ---------------------------------------------------------------------------
# Remediation actions - propose (Gemini, read-only) -> approve & run (the
# ONLY path that mutates AWS) / reject (audit-trail only). Mirrors the Log
# Investigation card above exactly for the async job-poll plumbing; see
# api/remediation_manager.py's module docstring for the full lifecycle and
# why every step is persisted to a growing history instead of a single
# latest result.
# ---------------------------------------------------------------------------

def _remediation_status_badge(status: str) -> str:
    """Same rendering as badges.status_badge(), but with this feature's
    own proposal-lifecycle statuses mapped onto the existing status-dot
    color kinds - proposed/approved read as "in progress", executed as
    success, execution_failed as failure, rejected as a neutral warning."""
    kind = {
        "proposed": "running", "approved": "running",
        "executed": "completed", "execution_failed": "failed", "rejected": "warning",
    }.get(status, "neutral")
    label = html.escape(str(status or "unknown").upper())
    return f'<span class="ao-badge ao-badge-{kind}">{label}</span>'


def _render_remediation_card(services, run_id: str, report: dict, report_key: str) -> None:
    investigation_id = _investigation_id_for(run_id, report)

    with card():
        card_title("Remediation Actions", "AI-proposed, human-approved actions to resolve this issue")

        if not investigation_id or report.get("resource_type") not in _REMEDIATION_SUPPORTED_TYPES:
            empty_state(
                "Remediation isn't available for this resource",
                "Only EC2 Instance and Auto Scaling Group resources support remediation actions.",
                "🛠️",
            )
            return

        error = st.session_state.pop(f"{_REMEDIATION_ERROR_KEY}_{report_key}", None)
        if error:
            st.error(error)

        propose_job_key = f"{_REMEDIATION_PROPOSE_JOB_KEY}_{report_key}"
        if st.session_state.get(propose_job_key):
            # A propose job is already in flight - poll it instead of
            # showing stale history/the button underneath it.
            _remediation_propose_pending_fragment(services, report_key, propose_job_key)
            return

        approve_job_key = f"{_REMEDIATION_APPROVE_JOB_KEY}_{report_key}"
        if st.session_state.get(approve_job_key):
            _remediation_approve_pending_fragment(services, report_key, approve_job_key)
            return

        try:
            history_data = services.remediation.get_history(investigation_id)
        except RemediationActionError as exc:
            st.info(str(exc))
            history_data = {"proposals": []}

        proposals = history_data.get("proposals") or []

        # The most recent still-"proposed" record (if any) is the one
        # actionable item - everything else is read-only history. Since
        # reject()/approve_and_execute() both move a proposal OUT of
        # "proposed" the moment it's decided, there is at most one
        # pending proposal at a time (the server itself never creates a
        # second one while an earlier one is still undecided here, since
        # propose() is only ever triggered by this button).
        pending = next((p for p in reversed(proposals) if p.get("status") == "proposed"), None)
        decided = [p for p in proposals if p is not pending]

        if decided:
            st.markdown(
                '<div style="font-size:11px; font-weight:700; letter-spacing:0.05em; color:var(--text-muted); '
                'margin-bottom:0.4rem;">HISTORY — what was tried, and what happened</div>',
                unsafe_allow_html=True,
            )
            for proposal in reversed(decided):
                _render_remediation_history_row(proposal)
            st.markdown("<div style='height:0.6rem'></div>", unsafe_allow_html=True)

        if pending:
            _render_remediation_pending_proposal(
                services, investigation_id, pending, report, report_key, approve_job_key
            )
            return

        if not proposals:
            st.markdown(
                '<div style="font-size:13px; color:var(--text-secondary); margin-bottom:0.6rem; line-height:1.5;">'
                "Gemini can propose one action — restarting a service, rebooting the instance, scaling an Auto "
                "Scaling Group, or clearing disk space — grounded in this investigation's own root cause. "
                "Nothing executes until you explicitly approve it, and every past attempt (if any) is shown "
                "to Gemini so it won't blindly repeat one that already didn't help."
                "</div>",
                unsafe_allow_html=True,
            )

        button_label = "🛠️ Propose Action" if not proposals else "🛠️ Propose Another Action"
        if st.button(button_label, key=f"remediation_propose_button_{report_key}", type="primary"):
            _start_remediation_propose(services, investigation_id, report_key, propose_job_key)


def _render_remediation_history_row(proposal: dict) -> None:
    action = proposal.get("action")
    params = proposal.get("params") or {}
    reason = proposal.get("reason") or ""
    status = proposal.get("status") or "unknown"
    execution_result = proposal.get("execution_result") or {}

    action_label = _REMEDIATION_ACTION_LABELS.get(action, action or "No action proposed")
    params_text = ", ".join(f"{k}={v}" for k, v in params.items())
    result_text = execution_result.get("error") or execution_result.get("status") or ""

    st.markdown(
        f"""
        <div style="padding:0.55rem 0; border-bottom:1px solid var(--border-subtle);">
          <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:0.3rem;">
            <span style="font-size:13.5px; font-weight:600; color:var(--text-primary);">
              {html.escape(action_label)}{(" · " + html.escape(params_text)) if params_text else ""}
            </span>
            {_remediation_status_badge(status)}
          </div>
          <div style="font-size:12.5px; color:var(--text-secondary); line-height:1.5;">
            <strong>Why:</strong> {html.escape(reason) if reason else "—"}
          </div>
          {f'<div style="font-size:12px; color:var(--text-muted); margin-top:2px;"><strong>What happened:</strong> {html.escape(str(result_text))}</div>' if result_text else ""}
        </div>
        """,
        unsafe_allow_html=True,
    )


def _render_remediation_pending_proposal(
    services, investigation_id: str, proposal: dict, report: dict, report_key: str, approve_job_key: str
) -> None:
    """Deliberately ordered top-to-bottom as: what happened -> what Gemini
    wants to do and why -> the approve/reject buttons, last. The human
    should be able to read and verify the first two sections before the
    action buttons are even in view, rather than everything arriving at
    once as a single glance."""
    action = proposal.get("action")
    params = proposal.get("params") or {}
    reason = proposal.get("reason") or ""
    proposal_id = proposal.get("proposal_id")

    root_cause = report.get("root_cause") or report.get("summary") or "No root cause recorded for this investigation."

    st.markdown(
        '<div style="font-size:11px; font-weight:700; letter-spacing:0.05em; color:var(--text-muted); '
        'margin-bottom:0.4rem;">WHAT HAPPENED</div>'
        f'<div style="background:var(--red-soft); border:1px solid rgba(239,68,68,0.3); border-radius:var(--radius-sm); '
        f'padding:0.75rem 1rem; font-size:13px; color:var(--text-primary); line-height:1.5; margin-bottom:0.9rem;">'
        f'{html.escape(str(root_cause))}</div>',
        unsafe_allow_html=True,
    )

    if action is None:
        st.markdown(
            '<div style="font-size:11px; font-weight:700; letter-spacing:0.05em; color:var(--text-muted); '
            'margin-bottom:0.4rem;">WHAT GEMINI RECOMMENDS</div>',
            unsafe_allow_html=True,
        )
        st.info(
            ("Gemini did not find an action worth proposing for this. " + reason) if reason
            else "Gemini did not find an action worth proposing for this."
        )
        if st.button("Dismiss", key=f"remediation_dismiss_{report_key}_{proposal_id}"):
            _handle_remediation_reject(services, investigation_id, proposal_id, report_key)
        return

    action_label = _REMEDIATION_ACTION_LABELS.get(action, action)
    params_text = ", ".join(f"{k}={v}" for k, v in params.items()) or "no parameters"

    st.markdown(
        f"""
        <div style="font-size:11px; font-weight:700; letter-spacing:0.05em; color:var(--text-muted); margin-bottom:0.4rem;">
          WHAT GEMINI WANTS TO DO — AWAITING YOUR APPROVAL
        </div>
        <div style="background:var(--amber-soft, rgba(245,158,11,0.1)); border:1px solid rgba(245,158,11,0.3);
                    border-radius:var(--radius-sm); padding:0.9rem 1.1rem; margin-bottom:0.5rem;">
          <div style="font-size:14px; font-weight:600; color:var(--text-primary); margin-bottom:4px;">
            {html.escape(action_label)} ({html.escape(params_text)})
          </div>
          <div style="font-size:13px; color:var(--text-secondary); line-height:1.5;">
            <strong>Why this action:</strong> {html.escape(reason) if reason else "—"}
          </div>
        </div>
        <div style="font-size:12px; color:var(--text-muted); margin-bottom:0.7rem;">
          Nothing has run yet. Review what happened and what's proposed above, then choose below.
        </div>
        """,
        unsafe_allow_html=True,
    )

    col_approve, col_reject = st.columns(2)
    with col_approve:
        if st.button(
            "✅ Approve & Run", key=f"remediation_approve_{report_key}_{proposal_id}",
            type="primary", width="stretch",
        ):
            _start_remediation_approve(services, investigation_id, proposal_id, report_key, approve_job_key)
    with col_reject:
        if st.button(
            "✖ Reject", key=f"remediation_reject_{report_key}_{proposal_id}", width="stretch",
        ):
            _handle_remediation_reject(services, investigation_id, proposal_id, report_key)


def _start_remediation_propose(services, investigation_id: str, report_key: str, propose_job_key: str) -> None:
    try:
        started = services.remediation.start_propose(investigation_id)
    except RemediationActionError as exc:
        st.session_state[f"{_REMEDIATION_ERROR_KEY}_{report_key}"] = str(exc)
        st.rerun()
        return

    st.session_state[propose_job_key] = {"job_id": started.get("job_id"), "investigation_id": investigation_id}
    st.rerun()


@st.fragment(run_every=2)
def _remediation_propose_pending_fragment(services, report_key: str, propose_job_key: str) -> None:
    job_info = st.session_state.get(propose_job_key)
    if not job_info:
        return

    try:
        status = services.remediation.get_job_status(job_info["investigation_id"], job_info["job_id"])
    except RemediationActionError:
        st.caption("🛠️ Asking Gemini to propose a remediation action… reconnecting to backend status feed…")
        return

    if status is None:
        st.session_state.pop(propose_job_key, None)
        st.session_state[f"{_REMEDIATION_ERROR_KEY}_{report_key}"] = (
            "Lost track of this remediation proposal (the backend may have restarted). Please try again."
        )
        st.rerun()
        return

    job_status = status.get("status")

    if job_status in ("QUEUED", "RUNNING"):
        st.caption("🛠️ Asking Gemini to propose a remediation action, grounded in this investigation's root cause…")
        return

    if job_status == "FAILED":
        st.session_state.pop(propose_job_key, None)
        st.session_state[f"{_REMEDIATION_ERROR_KEY}_{report_key}"] = status.get("error") or "Remediation proposal failed."
        st.rerun()
        return

    # COMPLETED - the proposal record is already persisted server-side;
    # drop the job and let the normal render path pick it up via
    # get_history() on the next rerun.
    st.session_state.pop(propose_job_key, None)
    st.rerun()


def _start_remediation_approve(
    services, investigation_id: str, proposal_id: str, report_key: str, approve_job_key: str
) -> None:
    try:
        started = services.remediation.start_approve(investigation_id, proposal_id)
    except RemediationActionError as exc:
        st.session_state[f"{_REMEDIATION_ERROR_KEY}_{report_key}"] = str(exc)
        st.rerun()
        return

    st.session_state[approve_job_key] = {
        "job_id": started.get("job_id"), "investigation_id": investigation_id, "proposal_id": proposal_id,
    }
    st.rerun()


@st.fragment(run_every=2)
def _remediation_approve_pending_fragment(services, report_key: str, approve_job_key: str) -> None:
    job_info = st.session_state.get(approve_job_key)
    if not job_info:
        return

    try:
        status = services.remediation.get_job_status(job_info["investigation_id"], job_info["job_id"])
    except RemediationActionError:
        st.caption("🛠️ Running the approved action on AWS… reconnecting to backend status feed…")
        return

    if status is None:
        st.session_state.pop(approve_job_key, None)
        st.session_state[f"{_REMEDIATION_ERROR_KEY}_{report_key}"] = (
            "Lost track of this remediation execution (the backend may have restarted). Check the history "
            "below before retrying - it may have already run."
        )
        st.rerun()
        return

    job_status = status.get("status")

    if job_status in ("QUEUED", "RUNNING"):
        st.caption("🛠️ Running the approved action on AWS…")
        return

    if job_status == "FAILED":
        st.session_state.pop(approve_job_key, None)
        st.session_state[f"{_REMEDIATION_ERROR_KEY}_{report_key}"] = status.get("error") or "Remediation execution failed."
        st.rerun()
        return

    # COMPLETED - the proposal record is already persisted server-side
    # (status "executed", with its execution_result) - drop the job and
    # let the normal render path pick it up via get_history().
    st.session_state.pop(approve_job_key, None)
    st.rerun()


def _handle_remediation_reject(services, investigation_id: str, proposal_id: str, report_key: str) -> None:
    try:
        services.remediation.reject(investigation_id, proposal_id)
    except RemediationActionError as exc:
        st.session_state[f"{_REMEDIATION_ERROR_KEY}_{report_key}"] = str(exc)
    st.rerun()


# ---------------------------------------------------------------------------
# Follow-up Q&A - "Ask AegisOps". Evidence-grounded questions about this
# specific resource's RCA - see api/follow_up_manager.py for the backend.
# This section only renders what the backend actually returns; it never
# computes, guesses, or fabricates an answer itself. The original RCA
# above is never modified by anything in this section.
# ---------------------------------------------------------------------------

_CONFIDENCE_COLORS = {
    "HIGH": ("#86efac", "rgba(34,197,94,0.14)"),
    "MEDIUM": ("#fdba74", "rgba(245,158,11,0.14)"),
    "LOW": ("#94a3b8", "rgba(148,163,184,0.14)"),
}


def _confidence_badge(confidence: str) -> str:
    fg, bg = _CONFIDENCE_COLORS.get(str(confidence or "").upper(), _CONFIDENCE_COLORS["LOW"])
    return f'<span style="background:{bg}; color:{fg}; padding:2px 9px; border-radius:999px; font-size:11px; font-weight:700;">{html.escape(str(confidence))}</span>'


def _investigation_id_for(run_id: str, report: dict) -> str | None:
    resource_id = report.get("report_id") or report.get("instance_id")
    if not resource_id:
        return None
    return f"{run_id}__{resource_id}"


def _render_conversation_turn(turn: dict) -> None:
    role = turn.get("role")
    content = turn.get("content") or ""

    if role == "user":
        st.markdown(
            f"""
            <div style="margin-bottom:0.6rem;">
              <div style="font-size:11px; font-weight:700; letter-spacing:0.05em; color:var(--text-muted); margin-bottom:3px;">YOU ASKED</div>
              <div style="font-size:14px; color:var(--text-primary);">{html.escape(str(content))}</div>
            </div>
            """,
            unsafe_allow_html=True,
        )
        return

    evidence_used = turn.get("evidence_used") or []
    evidence_html = ""
    if evidence_used:
        items = "".join(
            f'<div style="display:flex; gap:8px; padding:0.2rem 0;">'
            f'<span style="color:var(--text-muted); font-size:12px;">▸</span>'
            f'<span style="font-size:12.5px; color:var(--text-secondary); line-height:1.4;">'
            f'{html.escape(str(e.get("observation") or ""))}'
            f'{html.escape(" — " + str(e.get("signal"))) if e.get("signal") else ""}'
            f'{html.escape(" (" + str(e.get("timestamp")) + ")") if e.get("timestamp") else ""}</span></div>'
            for e in evidence_used if isinstance(e, dict) and e.get("observation")
        )
        if items:
            evidence_html = (
                '<div style="margin-top:0.5rem;">'
                '<div style="font-size:11px; font-weight:700; letter-spacing:0.05em; color:var(--text-muted); margin-bottom:2px;">EVIDENCE</div>'
                f"{items}</div>"
            )

    uncertainties = turn.get("uncertainties") or []
    uncertainty_html = ""
    if uncertainties:
        items = "".join(
            f'<div style="font-size:12px; color:var(--text-muted); padding:0.15rem 0;">⚠ {html.escape(str(u))}</div>'
            for u in uncertainties if u
        )
        uncertainty_html = f'<div style="margin-top:0.4rem;">{items}</div>'

    confidence = turn.get("confidence")
    confidence_html = _confidence_badge(confidence) if confidence else ""

    st.markdown(
        f"""
        <div style="background:var(--bg-elevated); border:1px solid var(--border-subtle); border-radius:var(--radius-sm);
                    padding:0.8rem 1rem; margin-bottom:0.8rem;">
          <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:8px; margin-bottom:0.4rem;">
            <div style="font-size:11px; font-weight:700; letter-spacing:0.05em; color:var(--text-muted);">AEGISOPS</div>
            {confidence_html}
          </div>
          <div style="font-size:14px; color:var(--text-primary); line-height:1.5;">{html.escape(str(content))}</div>
          {evidence_html}
          {uncertainty_html}
        </div>
        """,
        unsafe_allow_html=True,
    )


def _follow_up_input_key(report_key: str) -> str:
    """The composer's widget key, suffixed with a per-card version counter
    (see _handle_follow_up_question) that only advances after a
    successful submission. Popping a text_input's session_state entry and
    rerunning is enough on the Python side, but Streamlit's frontend can
    still leave a stale value rendered in the actual <input> element for
    a key it has already mounted once; bumping the version gives the
    composer a genuinely new widget key each time, forcing a fresh, truly
    empty input rather than relying on that in-place reset. The
    conversation history (a separate, persisted state) is never touched
    by this - only the composer's own widget identity changes."""
    version = st.session_state.get(f"follow_up_question_version_{report_key}", 0)
    return f"follow_up_question_{report_key}_v{version}"


def _render_follow_up_card(services, run_id: str, report: dict, report_key: str) -> None:
    investigation_id = _investigation_id_for(run_id, report)

    with card():
        card_title("Ask AegisOps", "Ask a question about this investigation")

        if not investigation_id:
            empty_state("Follow-up questions aren't available for this report", "", "💬")
            return

        error = st.session_state.pop(f"{_FOLLOW_UP_ERROR_KEY}_{report_key}", None)

        try:
            conversation_data = services.follow_up.get_conversation(investigation_id)
        except FollowUpActionError as exc:
            st.info(str(exc))
            conversation_data = {"conversation": []}

        conversation = conversation_data.get("conversation") or []

        if conversation:
            for turn in conversation:
                _render_conversation_turn(turn)
            st.markdown("<div style='height:0.4rem'></div>", unsafe_allow_html=True)

        if error:
            st.error(error)

        job_key = f"{_FOLLOW_UP_JOB_KEY}_{report_key}"
        if st.session_state.get(job_key):
            # A question is already in flight for this card - poll it
            # instead of showing the composer underneath it.
            _follow_up_pending_fragment(services, report_key, job_key)
            return

        input_key = _follow_up_input_key(report_key)
        col_input, col_button = st.columns([5, 1])
        with col_input:
            question = st.text_input(
                "Ask a question about this investigation…",
                key=input_key,
                label_visibility="collapsed",
                placeholder="Ask a question about this investigation…",
            )
        with col_button:
            ask_clicked = st.button("Ask", key=f"follow_up_ask_{report_key}", width="stretch", type="primary")

        if ask_clicked:
            _start_follow_up_question(services, investigation_id, question, report_key, input_key, job_key)


def _start_follow_up_question(
    services, investigation_id: str, question: str, report_key: str, input_key: str, job_key: str
) -> None:
    if not (question or "").strip():
        st.session_state[f"{_FOLLOW_UP_ERROR_KEY}_{report_key}"] = "Please enter a question before clicking Ask."
        st.rerun()
        return

    try:
        started = services.follow_up.start_ask(investigation_id, question)
    except FollowUpActionError as exc:
        # The composer is deliberately left untouched (no input_key
        # change, no pop) so the user's question is still there to retry.
        st.session_state[f"{_FOLLOW_UP_ERROR_KEY}_{report_key}"] = str(exc)
        st.rerun()
        return

    st.session_state[job_key] = {
        "job_id": started.get("job_id"), "investigation_id": investigation_id, "question": question,
    }
    # The question has been sent - advance the composer's version so it
    # renders as a brand new, genuinely empty widget - see
    # _follow_up_input_key(). The pending fragment below shows the
    # question being asked while AegisOps works on it.
    st.session_state[f"follow_up_question_version_{report_key}"] = (
        st.session_state.get(f"follow_up_question_version_{report_key}", 0) + 1
    )
    st.session_state.pop(input_key, None)
    st.rerun()


@st.fragment(run_every=2)
def _follow_up_pending_fragment(services, report_key: str, job_key: str) -> None:
    job_info = st.session_state.get(job_key)
    if not job_info:
        return

    # Show the question being asked right away, mirroring
    # _render_conversation_turn()'s own "YOU ASKED" bubble, while waiting.
    _render_conversation_turn({"role": "user", "content": job_info.get("question", "")})

    try:
        status = services.follow_up.get_ask_status(job_info["investigation_id"], job_info["job_id"])
    except FollowUpActionError:
        st.caption("⏳ AegisOps is reviewing the investigation evidence… reconnecting to backend status feed…")
        return

    if status is None:
        # job_id unknown to the backend (e.g. it restarted mid-question) -
        # surface as a clear failure instead of polling forever. Restore
        # the question into a fresh composer so it isn't lost.
        _restore_failed_question(
            report_key, job_key,
            question=job_info.get("question", ""),
            message="Lost track of this question (the backend may have restarted). Please ask again.",
        )
        st.rerun()
        return

    job_status = status.get("status")

    if job_status in ("QUEUED", "RUNNING"):
        st.caption("⏳ AegisOps is reviewing the investigation evidence…")
        return

    if job_status == "FAILED":
        _restore_failed_question(
            report_key, job_key,
            question=job_info.get("question", ""),
            message=status.get("error") or "The follow-up question failed.",
        )
        st.rerun()
        return

    # COMPLETED - the question + answer are already persisted server-side
    # (ask() itself appended the turn); drop the job and let the normal
    # render path above pick up the new conversation turn via
    # get_conversation() on the next rerun, exactly as before.
    st.session_state.pop(job_key, None)
    st.rerun()


def _restore_failed_question(report_key: str, job_key: str, *, question: str, message: str) -> None:
    """Drops a failed job and puts its question back in a fresh composer
    widget, so a failure never loses what the user typed - mirrors the
    old synchronous handler's behavior of simply leaving the box
    untouched, adapted for the fact the box was already cleared
    optimistically when the job started (see _start_follow_up_question)."""
    st.session_state.pop(job_key, None)
    st.session_state[f"{_FOLLOW_UP_ERROR_KEY}_{report_key}"] = message
    st.session_state[f"follow_up_question_version_{report_key}"] = (
        st.session_state.get(f"follow_up_question_version_{report_key}", 0) + 1
    )
    st.session_state[_follow_up_input_key(report_key)] = question
