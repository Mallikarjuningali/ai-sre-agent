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
    ordered oldest -> newest, each as [HH:MM, value], never padded when
    fewer than a full window exist.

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

    payload["H"] = [
        [point["timestamp"].astimezone(IST).strftime("%H:%M"), round(point["value"], round_digits)]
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
):
    """One CloudWatch get_metric_statistics() call -> a list of
    {"timestamp": datetime, "value": float} over the trailing
    lookback_minutes window at period_seconds granularity.

    Returns [] on any failure (logged via `logger` if given - never
    silently) or when the call succeeds with no datapoints in the
    window. Either way, [] means "no usable datapoints" to callers;
    fetch_metric_stats() below is where None-vs-confirmed-value
    actually gets decided.
    """

    try:
        end_time = datetime.now(UTC)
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

    Both are None/None when there was no data in the window (whether
    from a real exception or a genuinely empty response) - callers
    should degrade gracefully, never fabricate a value.
    """

    datapoints = fetch_metric_datapoints(
        cloudwatch_client, namespace, metric_name, dimensions, statistic,
        lookback_minutes, period_seconds, logger=logger,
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
