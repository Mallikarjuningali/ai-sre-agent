"""
=========================================================
AI SRE AGENT
Module : Time Window
Purpose:
    A single, explicit (start, end) UTC window - replaces the implicit
    "now minus a fixed lookback constant" every collector used to
    compute on its own. Used by the Single Resource Investigation path
    only: a custom window a user picks for a specific past incident,
    bounding CloudWatch metrics, the CloudTrail event scan, and (later)
    connector-based CloudTrail lookups to the same period, instead of
    each one silently assuming "right now."

    Full Investigation is untouched by this module - it keeps using the
    existing fixed METRIC_LOOKBACK_MINUTES/METRIC_TREND_LOOKBACK_MINUTES
    constants directly, exactly as before.
=========================================================
"""

from datetime import datetime, timedelta, UTC

# CloudWatch hard limit: a single GetMetricStatistics call returns at
# most this many datapoints - a period too fine for a wide window
# either errors or silently truncates, neither of which is safe to let
# through un-checked.
MAX_DATAPOINTS_PER_CALL = 1440

# CloudWatch's own retention-by-resolution rule (see "Statistics
# aggregation" in the CloudWatch docs): a period finer than what's
# listed here is no longer guaranteed to have been retained once a
# datapoint is more than this many days old. Finest-first, so
# select_period_seconds() below can early-exit on the first row whose
# resolution the window's age still qualifies for.
_RETENTION_LADDER = (
    (60, 15),       # 1 min resolution retained for 15 days
    (300, 63),      # 5 min resolution retained for 63 days
    (3600, 455),    # 1 hour resolution retained for 455 days
)

# Hard ceiling - CloudWatch's own 1-hour-resolution retention window.
# A window starting further back than this would return nothing no
# matter what period is chosen, so it's rejected up front with a clear
# reason instead of a confusing empty result later.
MAX_WINDOW_AGE_DAYS = 455

# CloudTrail Event History's own retention ceiling (management events,
# no long-lived Trail configured) - a window starting further back than
# this always returns empty, so it's rejected the same way.
MAX_CLOUDTRAIL_AGE_DAYS = 90


class InvalidTimeWindowError(Exception):
    """A requested (start, end) window is unusable - end before/equal to
    start, in the future, or further back than AWS itself retains data
    for the thing being queried."""


class TimeWindow:
    """An explicit, validated UTC (start, end) pair."""

    def __init__(self, start: datetime, end: datetime):
        if start.tzinfo is None or end.tzinfo is None:
            raise InvalidTimeWindowError("start/end must be timezone-aware.")

        start = start.astimezone(UTC)
        end = end.astimezone(UTC)

        if end <= start:
            raise InvalidTimeWindowError(f"end ({end.isoformat()}) must be after start ({start.isoformat()}).")

        now = datetime.now(UTC)
        if start > now:
            raise InvalidTimeWindowError(f"start ({start.isoformat()}) cannot be in the future.")

        self.start = start
        self.end = min(end, now)

    @property
    def duration_seconds(self) -> float:
        return (self.end - self.start).total_seconds()

    def to_dict(self) -> dict:
        """{"start", "end"} as ISO strings - the shape every collector's
        raw output (see collector/cloudwatch.py etc.) persists this
        window as, so a later-run, separate feature (Log Investigation's
        upcoming 7-day age cap) can read back the REAL requested window
        instead of trying to reverse-engineer it from a metric's own
        "HH:MM"-only H timestamps, which is lossy for anything over a
        day old."""
        return {"start": self.start.isoformat(), "end": self.end.isoformat()}

    @classmethod
    def default(cls, lookback_minutes: int, end: datetime | None = None) -> "TimeWindow":
        """The "no custom window given" path - same shape every
        collector used to compute inline (end = now, start = end minus a
        fixed lookback)."""
        end = end or datetime.now(UTC)
        return cls(start=end - timedelta(minutes=lookback_minutes), end=end)

    def __repr__(self) -> str:
        return f"TimeWindow({self.start.isoformat()} -> {self.end.isoformat()})"


def validate_cloudwatch_age(window: TimeWindow) -> None:
    """Raises if `window.start` is further back than CloudWatch retains
    any resolution for - called before building a custom window's
    collector calls, not on the default path (which is always well
    within range)."""
    age_days = (datetime.now(UTC) - window.start).days
    if age_days > MAX_WINDOW_AGE_DAYS:
        raise InvalidTimeWindowError(
            f"Window starts {age_days} days ago - CloudWatch only retains metric data for "
            f"{MAX_WINDOW_AGE_DAYS} days."
        )


def validate_cloudtrail_age(window: TimeWindow) -> None:
    """Raises if `window.start` is further back than CloudTrail Event
    History retains management events for (no long-lived Trail assumed)."""
    age_days = (datetime.now(UTC) - window.start).days
    if age_days > MAX_CLOUDTRAIL_AGE_DAYS:
        raise InvalidTimeWindowError(
            f"Window starts {age_days} days ago - CloudTrail Event History only retains "
            f"events for {MAX_CLOUDTRAIL_AGE_DAYS} days."
        )


def resolve_cloudwatch_args(time_window: "TimeWindow | None", default_lookback_minutes: int, default_period_seconds: int):
    """The one place a collector turns an optional custom TimeWindow (or
    its absence) into the (lookback_minutes, period_seconds, end_time)
    triple utils/metric_stats.py's fetch_metric_datapoints()/
    fetch_metric_stats() take.

    No window given -> today's unchanged defaults, end_time=None (="now").
    A window given -> validated against CloudWatch's own retention limit,
    with a period picked to fit the window under the datapoint cap.
    """
    if time_window is None:
        return default_lookback_minutes, default_period_seconds, None

    validate_cloudwatch_age(time_window)
    lookback_minutes = time_window.duration_seconds / 60
    period_seconds = select_period_seconds(time_window)
    return lookback_minutes, period_seconds, time_window.end


_PERIOD_LADDER = (300, 900, 1800, 3600, 10800, 86400, 259200)

# Readability floor - independent of the datapoint cap and of CloudWatch's
# own retention. A 5-6 hour window at 1-minute resolution is 300-360
# points: technically well under MAX_DATAPOINTS_PER_CALL, but far more
# than anyone wants to read or than Gemini needs to reason over a window
# that wide. Each row's period is the granularity sensible for a span up
# to its cutoff - picked to match how an operator actually thinks about
# these windows, not just AWS's own limits.
_SPAN_READABILITY_LADDER = (
    (3600, 300),              # up to 1 hour -> 5 min
    (3600 * 3, 900),          # up to 3 hours -> 15 min
    (3600 * 6, 1800),         # up to 6 hours -> 30 min
    (3600 * 24, 3600),        # up to 1 day (covers "12 hours" too) -> 1 hour
    (3600 * 24 * 7, 10800),   # up to 7 days -> 3 hour
    (3600 * 24 * 90, 86400),  # up to 90 days (covers "30 days" too) -> 1 day
)


def _span_readability_period(duration_seconds: float) -> int:
    for cutoff_seconds, period_seconds in _SPAN_READABILITY_LADDER:
        if duration_seconds <= cutoff_seconds:
            return period_seconds
    return 259200  # beyond 90 days -> 3 day


def _retention_floor_period(age_days: float) -> int:
    for period_seconds, retained_for_days in _RETENTION_LADDER:
        if age_days <= retained_for_days:
            return period_seconds
    # Older than CloudWatch's own longest-retained resolution -
    # validate_cloudwatch_age() should already have rejected this window
    # before select_period_seconds() is ever called on it; 1-hour is the
    # coarsest row the retention ladder itself defines.
    return _RETENTION_LADDER[-1][0]


def select_period_seconds(window: TimeWindow) -> int:
    """The period this window's CloudWatch calls should use - the
    coarsest of three independent floors, each a reason this can't be
    finer than it is:

      1. Readability (_span_readability_period) - a human-sensible
         granularity for a window this wide (see its own docstring).
      2. Retention (_retention_floor_period) - never finer than the
         resolution CloudWatch still actually has for data this old.
      3. The hard MAX_DATAPOINTS_PER_CALL cap on one GetMetricStatistics
         call - enforced last, by walking up _PERIOD_LADDER, since
         neither of the above two guarantees it on its own for a window
         both wide AND old (e.g. straddling two tiers awkwardly).
    """
    age_days = (datetime.now(UTC) - window.start).days

    period = max(
        _span_readability_period(window.duration_seconds),
        _retention_floor_period(age_days),
    )

    while window.duration_seconds / period > MAX_DATAPOINTS_PER_CALL:
        coarser = [p for p in _PERIOD_LADDER if p > period]
        period = coarser[0] if coarser else period * 2

    return period
