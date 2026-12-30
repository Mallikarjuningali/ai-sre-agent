"""
Run Command page — a deliberately separate, human-only admin tool.
Pick an instance, type any shell command, confirm, run it via AWS
Systems Manager Run Command, see the output. No Gemini involvement, no
fixed action menu, unlike the Remediation card on the Investigation
Report page (components/views/report_viewer.py) — the explicit
confirmation dialog below is the only thing standing between typing a
command and it running on real infrastructure.
"""
from __future__ import annotations

import html

import streamlit as st

from services import RunCommandActionError

from ..badges import status_badge
from ..cards import card, card_title, empty_state
from ..formatting import format_datetime
from ..topbar import page_header

_RESULT_KEY = "run_command_last_result"
_ERROR_KEY = "run_command_error"


def _resource_display_text(resource: dict) -> str:
    label = resource.get("label") or resource.get("id")
    return f"{label} ({resource['id']})" if label != resource.get("id") else resource["id"]


def render(services, config) -> None:
    page_header(
        "Run Command",
        "Run a shell command on an instance via AWS Systems Manager — human-typed, not AI-proposed.",
    )

    if not services.run_command.is_live:
        with card():
            card_title("Run Command")
            empty_state(
                "Run Command requires a REST backend",
                "Configure one on the Settings page.",
                "⌨️",
            )
        return

    with card():
        card_title("Run a command", "Nothing executes until you confirm")

        st.markdown(
            '<div style="background:var(--red-soft); border:1px solid rgba(239,68,68,0.35); '
            'border-radius:var(--radius-sm); padding:0.75rem 1rem; font-size:13px; '
            'color:var(--text-primary); line-height:1.5; margin-bottom:0.9rem;">'
            "⚠️ This runs immediately on the real instance, with whatever privileges the SSM agent "
            "has there (typically root). There is no allowlist, no AI review, and no undo — you are "
            "the only safety check."
            "</div>",
            unsafe_allow_html=True,
        )

        error = st.session_state.pop(_ERROR_KEY, None)
        if error:
            st.error(error)

        inventory = services.resource_discovery.discover()
        instances = inventory.get("EC2 Instance") or []

        if not instances:
            empty_state("No EC2 instances discovered", "Nothing to target yet.", "🖥️")
            return

        sorted_instances = sorted(instances, key=lambda r: _resource_display_text(r).lower())
        options = {_resource_display_text(r): r["id"] for r in sorted_instances}
        selected_label = st.selectbox("Instance", list(options.keys()), key="run_command_instance")
        instance_id = options[selected_label]

        command = st.text_area(
            "Command",
            key="run_command_text",
            placeholder="e.g. df -h",
            height=100,
        )

        if st.button("▶ Run Command", key="run_command_submit", type="primary"):
            if not command or not command.strip():
                st.session_state[_ERROR_KEY] = "Type a command first."
                st.rerun()
            else:
                _confirm_run_dialog(services, instance_id, selected_label, command)

        result = st.session_state.get(_RESULT_KEY)
        if result:
            _render_result(result)

    _render_history_card(services)


@st.dialog("Run this command now?")
def _confirm_run_dialog(services, instance_id: str, instance_label: str, command: str) -> None:
    st.write(f"**Instance:** `{instance_label}`")
    st.text(command)
    st.caption("This will run now, with no further confirmation. There is no undo.")

    col_cancel, col_confirm = st.columns(2)
    with col_cancel:
        if st.button("Cancel", key="run_command_cancel", width="stretch"):
            st.rerun()
    with col_confirm:
        if st.button("Run Now", key="run_command_confirm", type="primary", width="stretch"):
            _perform_run(services, instance_id, instance_label, command)


def _perform_run(services, instance_id: str, instance_label: str, command: str) -> None:
    try:
        with st.spinner(f"Running on {instance_label}…"):
            result = services.run_command.run_command(instance_id, command)
    except RunCommandActionError as exc:
        st.session_state[_ERROR_KEY] = str(exc)
        st.rerun()
        return

    st.session_state[_RESULT_KEY] = {
        "instance_label": instance_label, "command": command, **result,
    }
    st.rerun()


def _render_result(result: dict) -> None:
    st.markdown(
        '<div style="font-size:11px; font-weight:700; letter-spacing:0.05em; color:var(--text-muted); '
        'margin:0.9rem 0 0.4rem;">LAST RESULT</div>',
        unsafe_allow_html=True,
    )
    st.markdown(
        f'<div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:0.5rem;">'
        f'<span style="font-size:13px; color:var(--text-secondary);">'
        f'{html.escape(result.get("instance_label", ""))} · <code>{html.escape(result.get("command", ""))}</code>'
        f'</span>{status_badge(result.get("status", "unknown"))}</div>',
        unsafe_allow_html=True,
    )
    if result.get("stdout"):
        st.caption("stdout")
        st.text(result["stdout"])
    if result.get("stderr"):
        st.caption("stderr")
        st.text(result["stderr"])
    if not result.get("stdout") and not result.get("stderr"):
        st.caption("(no output)")


def _render_history_card(services) -> None:
    with card():
        card_title("Recent Commands", "Full append-only audit trail, across all instances")
        try:
            records = services.run_command.get_history()
        except RunCommandActionError as exc:
            st.info(str(exc))
            return

        if not records:
            empty_state("No commands run yet", "Everything you run here is recorded.", "📜")
            return

        for record in reversed(records[-25:]):
            result = record.get("result") or {}
            status = result.get("status") or record.get("status") or "unknown"
            when = format_datetime(record.get("ran_at")) if record.get("ran_at") else ""
            st.markdown(
                f"""
                <div style="padding:0.55rem 0; border-bottom:1px solid var(--border-subtle);">
                  <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:0.25rem;">
                    <span style="font-size:13px; color:var(--text-primary);">
                      <strong>{html.escape(str(record.get("instance_id", "")))}</strong> ·
                      <code>{html.escape(str(record.get("command", "")))}</code>
                    </span>
                    {status_badge(status)}
                  </div>
                  <div style="font-size:11.5px; color:var(--text-muted);">{html.escape(when)}</div>
                </div>
                """,
                unsafe_allow_html=True,
            )
