"""
=========================================================
AI SRE AGENT

Module:
Prompt Builder

Purpose:
Prepare AI prompts from infrastructure context.
=========================================================
"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from llm.sanitizer import Sanitizer
from utils.path_safety import validate_file_id

# output/prompts/ is a live debugging directory, not investigation history
# (that's what output/archive/<run_id>/prompts/ is for) - capped at the
# newest N files so it never grows indefinitely.
MAX_PROMPT_FILES = 5


class PromptBuilder:

    def __init__(self):
        self.sanitizer = Sanitizer()

        self.project_root = Path(__file__).resolve().parent.parent

        self.context_directory = (
            self.project_root /
            "output" /
            "context"
        )

        self.prompt_directory = (
            self.project_root /
            "output" /
            "prompts"
        )

        self.prompt_directory.mkdir(
            parents=True,
            exist_ok=True
        )

    def load_context(self, filename):

        file_path = self.context_directory / filename

        with open(
            file_path,
            "r",
            encoding="utf-8"
        ) as file:

            return json.load(file)

    def _find_history(self, node):
        """First {"H": [...]} trend array found anywhere in the sanitized
        context - its location differs by resource type (EC2's nested
        cloudwatch block vs a first-class Load Balancer/Auto Scaling
        Group's own top-level metrics), but every metric in one
        investigation shares the same window/period (utils/
        time_window.py), so the first one found describes all of them."""
        if isinstance(node, dict):
            history = node.get("H")
            if isinstance(history, list) and history and isinstance(history[0], (list, tuple)):
                return history
            for value in node.values():
                found = self._find_history(value)
                if found:
                    return found
        elif isinstance(node, list):
            for item in node:
                found = self._find_history(item)
                if found:
                    return found
        return None

    def _parse_label(self, label):
        """Parses an H timestamp label in either format
        utils/metric_stats.py::build_metric_payload() can produce -
        "DD-Mon HH:MM" (multi-day window) or "HH:MM" (same-day window) -
        trying the date-aware one first since it's the more specific
        shape. Returns None if label matches neither."""
        for fmt in ("%d-%b %H:%M", "%H:%M"):
            try:
                return datetime.strptime(label, fmt)
            except (ValueError, TypeError):
                continue
        return None

    def _elapsed_minutes(self, earlier_label, later_label):
        """Minutes from earlier_label to later_label, both H timestamp
        labels, oldest-first per build_metric_payload()'s own ordering.
        strptime defaults both to year 1900 - harmless for a same-day
        "HH:MM" pair, and for "DD-Mon HH:MM" the while-loop below rolls
        a year forward exactly like the old HH:MM-only day-wrap fix used
        to, so a window crossing a year boundary (e.g. Dec -> Jan) still
        comes out positive. Returns None if either label is unparseable."""
        earlier = self._parse_label(earlier_label)
        later = self._parse_label(later_label)
        if earlier is None or later is None:
            return None
        while later < earlier:
            later += timedelta(days=366)
        return (later - earlier).total_seconds() / 60

    def _format_duration(self, minutes):
        minutes = int(round(minutes))
        if minutes < 60:
            return f"{minutes} minute{'s' if minutes != 1 else ''}"
        if minutes < 24 * 60:
            hours, rem = divmod(minutes, 60)
            text = f"{hours} hour{'s' if hours != 1 else ''}"
            if rem:
                text += f" {rem} minute{'s' if rem != 1 else ''}"
            return text
        days, rem_minutes = divmod(minutes, 24 * 60)
        hours = rem_minutes // 60
        text = f"{days} day{'s' if days != 1 else ''}"
        if hours:
            text += f" {hours} hour{'s' if hours != 1 else ''}"
        return text

    def _describe_history_window(self, context):
        """The H-field explanation paragraph, computed from the real
        span/period actually present in this context's own metric
        history - never a hardcoded assumption. Before this, the prompt
        always claimed "previous one hour, sampled every five minutes"
        even when a Single Resource Investigation custom time window
        (utils/time_window.py) produced a completely different span/
        period - actively misleading Gemini about how far apart its own
        samples really are."""
        history = self._find_history((context or {}).get("context") or {})

        fallback = (
            "H is the complete history of samples actually collected for "
            "this investigation's time window (never padded). Each entry "
            "is [timestamp, value]; index 0 is the oldest sample, the last "
            "entry is the newest. Read the actual spacing between samples "
            "from the timestamps themselves rather than assuming any fixed "
            "interval."
        )
        if not history or len(history) < 2:
            return fallback

        period_minutes = self._elapsed_minutes(history[0][0], history[1][0])
        span_minutes = self._elapsed_minutes(history[0][0], history[-1][0])
        if period_minutes is None or span_minutes is None:
            return fallback

        date_aware = " " in str(history[0][0])
        timestamp_note = (
            'timestamp is "DD-Mon HH:MM" in IST'
            if date_aware
            else "timestamp is HH:MM in IST"
        )

        return (
            f"H is the complete history of samples for this investigation's "
            f"time window - {self._format_duration(span_minutes)}, sampled "
            f"every {self._format_duration(period_minutes)} "
            f"({len(history)} points; never padded when fewer exist). Each "
            f"entry is [timestamp, value], where {timestamp_note} and "
            f"represents the local investigation time; index 0 is the "
            f"oldest sample, the last entry is the newest. Nothing about H "
            f"has been interpreted for you - it is the raw sequence."
        )

    def build_prompt(self, context):
        context = self.sanitizer.sanitize(context)
        history_description = self._describe_history_window(context)
        prompt = f"""
You are an AWS Principal Site Reliability Engineer.

Analyze the following infrastructure.

Return ONLY valid JSON.

Do not include markdown.
Do not include explanations outside JSON.
Do not wrap the JSON inside ```.

Return this exact schema:

{{
    "severity": "",
    "confidence": 0,
    "root_cause": "",
    "summary": "",
    "evidence": [],
    "recommendations": []
}}

Every metric below (cpu, memory, disk, network_in, network_out, status_check,
request_count, target_response_time, http_4xx, http_5xx, healthy_hosts,
unhealthy_hosts, desired_capacity, in_service_instances, pending_instances)
is encoded in this compact format (illustrative shape only, not real
infrastructure data):

{{
    "U": "<unit>",
    "TH": {{ "V": "<threshold value>", "OP": "<GT|GTE|LT|LTE|EQ>" }},
    "H": [ ["<HH:MM>", "<value>"], ["<HH:MM>", "<value>"] ]
}}

U is the metric's unit (e.g. "%", "Bytes", "Count", "Seconds").

TH is OPTIONAL - present only when this exact metric, for this exact
resource, has a matching configured CloudWatch Alarm. When present, TH.V
is that alarm's actual configured threshold value and TH.OP is its actual
comparison operator (GT/GTE/LT/LTE/EQ) - both retrieved from AWS, never
invented or defaulted by the backend. A metric with no TH simply has no
CloudWatch Alarm configured for it right now - that absence is itself
meaningful and should not be treated as "no threshold exists" in any
permanent sense, only "none is configured today."

{history_description}

Analyze the complete historical sequence in H for every metric, not only
the most recent sample. Determine for each: sustained increases, sustained
decreases, transient spikes that already recovered, oscillation between
high and low values, general instability, gradual degradation, recovery
patterns, repeated crossings of TH.V, and periods of persistent violation
of TH (using TH.OP to know which direction constitutes a breach). Flag any
sample that stands out sharply against the rest of its own H as possibly
abnormal.

Do not treat metrics independently. Correlate historical behavior across
all available metrics - CPU, memory, disk, network, ALB metrics, and Auto
Scaling metrics - looking for sudden changes that line up in time across
more than one metric. Then correlate that behavior with the CloudTrail
events, Auto Scaling activities, Load Balancer health, and infrastructure
state elsewhere in this context. Reason across the complete timeline before
concluding a root cause, and base your conclusions on evidence from the
historical sequences, not solely on the final sample of any one metric.

Infrastructure Context:

{json.dumps(context, separators=(",", ":"))}
"""
        self._save_prompt(context["instance_id"], prompt)

        return prompt

    def _save_prompt(self, resource_id, prompt):
        """Debug-only artifact: persists the exact string handed to
        LLMEngine.analyze() next, byte-for-byte - no reformatting, no
        regeneration. Never affects what's actually sent to Gemini."""

        file_path = self.prompt_directory / f"{validate_file_id(resource_id, 'resource_id')}.txt"

        with open(
            file_path,
            "w",
            encoding="utf-8"
        ) as file:

            file.write(prompt)

        self._cleanup_old_prompts()

    def _cleanup_old_prompts(self):
        """Keeps only the MAX_PROMPT_FILES most recently written prompts in
        the live output/prompts/ directory. output/archive/ is never
        touched here - archived prompts are investigation history, not
        live debug state."""

        prompt_files = sorted(
            self.prompt_directory.glob("*.txt"),
            key=lambda path: path.stat().st_mtime,
        )

        excess = len(prompt_files) - MAX_PROMPT_FILES

        for stale_file in prompt_files[:max(excess, 0)]:
            stale_file.unlink()
