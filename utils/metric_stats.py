"""
=========================================================
AI SRE AGENT
Module : Metric Statistics
Purpose:
    Format a window of raw CloudWatch datapoints into the compact
    telemetry payload Gemini reasons over:

        {"U": "%", "TH": {"V": 80, "OP": "GT"}, "H": [["13:00", 18], ...]}

    No computation happens here or anywhere else in this codebase - not
    latest/minimum/maximum/average, not trend, not anomaly, not breach
    duration. Unit (U) and threshold (TH) are facts the caller already
    knows about the metric (what it measures, what its configured
    threshold is) - never derived from the datapoints. H is the complete
    ordered history, unmodified beyond formatting; Gemini performs every
    interpretation over it.

    Purely a formatting function - holds no state and writes nothing to
    disk. The datapoints handed to build_metric_payload() exist only for
    the duration of one collector call, exactly like everything else in
    output/raw/ - only the payload this module returns is ever persisted.
=========================================================
"""

from datetime import datetime, timedelta, UTC
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

# =========================================================
# Public API
# =========================================================


def build_metric_payload(datapoints, unit, threshold_value=None, threshold_operator=None, round_digits=2):
    """
    datapoints : list of {"timestamp": datetime, "value": float}, any order.
    unit : the metric's unit ("%", "Bytes", "Count", "Seconds", ...) - a
        fact about the metric, not computed.
    threshold_value / threshold_operator : the metric's configured
        threshold, if it has one. threshold_operator is one of
        "GT" | "GTE" | "LT" | "LTE" | "EQ". Also a fact, not computed
        from the data - "TH" is omitted from the payload entirely when
        the metric has no meaningful fixed threshold (e.g. NetworkIn).

    Returns {"U", "TH"?, "H"} - H is every datapoint in the window,
    ordered oldest -> newest, each as [timestamp, value], never padded
    when fewer than a full window exist.

    timestamp is "HH:MM" when every datapoint falls on the same IST
    calendar day (the original format, unchanged) - but "DD-Mon HH:MM"
    when the window spans more than one IST calendar day (the Single
    Resource Investigation custom time-window feature, utils/
    time_window.py, allows windows up to months wide). Bare "HH:MM" over
    a multi-day span would be ambiguous - several points could land on
    the same time-of-day on different days - so the date is included
    whenever that ambiguity is actually possible, and left out otherwise
    to keep the common (short-window) case exactly as it was.

    Returns None if datapoints is empty - callers should treat that the
    same as "metric unavailable" (e.g. CloudWatch Agent not installed),
    per "continue gracefully, include only what's available".
    """

    if not datapoints:
        return None

    ordered = sorted(datapoints, key=lambda point: point["timestamp"])

    payload = {"U": unit}

    if threshold_value is not None:
        payload["TH"] = {"V": threshold_value, "OP": threshold_operator}

    spans_multiple_days = (
        ordered[0]["timestamp"].astimezone(IST).date()
        != ordered[-1]["timestamp"].astimezone(IST).date()
    )
    timestamp_format = "%d-%b %H:%M" if spans_multiple_days else "%H:%M"

    payload["H"] = [
        [point["timestamp"].astimezone(IST).strftime(timestamp_format), round(point["value"], round_digits)]
        for point in ordered
    ]

    return payload


# =========================================================
# Shared CloudWatch Fetch (issue #14)
# =========================================================
# collector/cloudwatch.py, collector/alb.py and collector/autoscaling.py
# each carried their own copy of a get_metric_datapoints()/
# get_metric_stats() pair, identical in structure but already drifting:
# cloudwatch.py's own copy caught and discarded the CloudWatch exception
# with NO logging at all, unlike alb.py's/autoscaling.py's (which both
# log it) - a failed CloudWatch call for an EC2 instance's trend data
# used to fail completely silently, with no record anywhere that
# anything had gone wrong. The three collectors keep their own module-
# level boto3 CloudWatch client and their own public
# get_metric_datapoints()/get_metric_stats() names/signatures (alb.py
# and cloudwatch.py take namespace+dimensions directly; autoscaling.py
# wraps these with its own ASG-specific (metric_name, asg_name)
# signature) - only the actual fetch/format logic moves here.


def fetch_metric_datapoints(
    cloudwatch_client,
    namespace,
    metric_name,
    dimensions,
    statistic,
    lookback_minutes,
    period_seconds,
    logger=None,
    end_time=None,
):
    """One CloudWatch get_metric_statistics() call -> a list of
    {"timestamp": datetime, "value": float} over the trailing
    lookback_minutes window at period_seconds granularity, ending at
    `end_time` (defaults to now).

    end_time is the Single Resource Investigation custom time-window
    hook (utils/time_window.py) - a caller investigating a past
    incident passes the window's own end instead of "now," and a
    lookback_minutes/period_seconds pair derived from that same window
    (see utils.time_window.select_period_seconds). The default path
    (no custom window) is unchanged: end_time=None means "now," exactly
    as before.

    Returns [] on any failure (logged via `logger` if given - never
    silently) or when the call succeeds with no datapoints in the
    window. Either way, [] means "no usable datapoints" to callers;
    fetch_metric_stats() below is where None-vs-confirmed-value
    actually gets decided.
    """

    try:
        end_time = end_time or datetime.now(UTC)
        start_time = end_time - timedelta(minutes=lookback_minutes)

        response = cloudwatch_client.get_metric_statistics(
            Namespace=namespace,
            MetricName=metric_name,
            Dimensions=dimensions,
            StartTime=start_time,
            EndTime=end_time,
            Period=period_seconds,
            Statistics=[statistic],
        )

        return [
            {"timestamp": point["Timestamp"], "value": point[statistic]}
            for point in response["Datapoints"]
        ]

    except Exception as exc:

        if logger is not None:
            logger.error(f"{metric_name}: {exc}")

        return []


def fetch_metric_stats(
    cloudwatch_client,
    namespace,
    metric_name,
    dimensions,
    alarm_lookup,
    statistic,
    unit,
    lookback_minutes,
    period_seconds,
    logger=None,
    round_digits=2,
    end_time=None,
):
    """One CloudWatch call -> (latest_value, telemetry_payload).

    latest_value is a plain rounded number (or None) - kept only for
    the existing snapshot fields the raw record and dashboard_export.py
    already depend on. build_metric_payload() returns {"U", "TH", "H"}
    only - no interpreted or derived values, not even "latest".

    TH is never hardcoded: alarm_lookup.find_threshold() is queried
    with this exact same namespace/metric_name/dimensions used to fetch
    the datapoints, and only returns a value when a real CloudWatch
    Alarm matches it.

    end_time: see fetch_metric_datapoints()'s docstring - the Single
    Resource Investigation custom time-window hook.

    Both are None/None when there was no data in the window (whether
    from a real exception or a genuinely empty response) - callers
    should degrade gracefully, never fabricate a value.
    """

    datapoints = fetch_metric_datapoints(
        cloudwatch_client, namespace, metric_name, dimensions, statistic,
        lookback_minutes, period_seconds, logger=logger, end_time=end_time,
    )

    if not datapoints:
        return None, None

    latest_point = max(datapoints, key=lambda point: point["timestamp"])

    threshold = alarm_lookup.find_threshold(namespace, metric_name, dimensions)

    payload = build_metric_payload(
        datapoints,
        unit=unit,
        threshold_value=threshold["V"] if threshold else None,
        threshold_operator=threshold["OP"] if threshold else None,
        round_digits=round_digits,
    )

    return round(latest_point["value"], round_digits), payload
