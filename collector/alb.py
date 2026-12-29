"""
=========================================================
AI SRE AGENT
Module : ALB Collector
Author : Mallikarjun
Purpose:
    Discover Application Load Balancers, Target Groups,
    Target Health and collect CloudWatch metrics
    for AI Root Cause Analysis.
=========================================================
"""

# =========================================================
# Import Required Libraries
# =========================================================
from datetime import datetime, timedelta, UTC

from utils.writer import write_json
from utils.aws_clients import (
    get_elbv2_client,
    get_cloudwatch_client
)
from utils.logger import get_logger
from utils.metric_stats import build_metric_payload, fetch_metric_datapoints, fetch_metric_stats
from utils.alarm_lookup import AlarmLookup
from utils.time_window import resolve_cloudwatch_args
from config.settings import METRIC_LOOKBACK_MINUTES, METRIC_TREND_LOOKBACK_MINUTES, METRIC_TREND_PERIOD_SECONDS
# =========================================================
# Configure Logger
# =========================================================

logger = get_logger(__name__)



# =========================================================
# Create AWS Clients
# =========================================================
elbv2 = get_elbv2_client()

cloudwatch = get_cloudwatch_client()
# =========================================================
# Discover Application Load Balancers
# =========================================================

def discover_load_balancers():
    """
    Discover all Application Load Balancers
    in the AWS account.
    """

    logger.info("Discovering ALBs...")

    albs = []

    paginator = elbv2.get_paginator(
        "describe_load_balancers"
    )

    for page in paginator.paginate():

        for lb in page["LoadBalancers"]:

            if lb["Type"] != "application":
                continue

            albs.append(lb)

    logger.info(f"Found {len(albs)} ALBs")

    return albs


# =========================================================
# Discover Target Groups
# =========================================================

def discover_target_groups(lb_arn):
    """
    Return all Target Groups attached
    to an ALB.
    """

    response = elbv2.describe_target_groups(
        LoadBalancerArn=lb_arn
    )

    return response["TargetGroups"]


# =========================================================
# Discover Target Health
# =========================================================

def discover_target_health(target_group_arn):
    """
    Return health information
    for all registered targets.
    """

    response = elbv2.describe_target_health(
        TargetGroupArn=target_group_arn
    )

    targets = []

    for target in response["TargetHealthDescriptions"]:

        targets.append({

            "instance_id": target["Target"]["Id"],

            "port": target["Target"]["Port"],

            "health": target["TargetHealth"]["State"],

            "reason": target["TargetHealth"].get(
                "Reason",
                ""
            ),

            "description": target["TargetHealth"].get(
                "Description",
                ""
            )

        })

    return targets

# =========================================================
# Convert ALB ARN to CloudWatch Dimension
# =========================================================

def get_alb_dimension(lb_arn):
    """
    Convert ALB ARN to CloudWatch metric dimension.

    Example ARN:

    arn:aws:elasticloadbalancing:us-east-1:123456789012:
    loadbalancer/app/prod-alb/50dc6c495c0c9188

    Returns:

    app/prod-alb/50dc6c495c0c9188
    """

    try:

        return lb_arn.split("loadbalancer/")[1]

    except IndexError:

        logger.error(
            f"Invalid ALB ARN: {lb_arn}"
        )

        return None
# =========================================================
# Convert Target Group ARN to CloudWatch Dimension
# =========================================================

def get_target_group_dimension(target_group_arn):
    """
    Convert Target Group ARN to CloudWatch metric dimension.

    Example ARN:

    arn:aws:elasticloadbalancing:us-east-1:123456789012:
    targetgroup/web-tg/6d0ecf831eec9f09

    Returns:

    targetgroup/web-tg/6d0ecf831eec9f09
    """

    try:

        return "targetgroup/" + target_group_arn.split(
            "targetgroup/"
        )[1]

    except IndexError:

        logger.error(
            f"Invalid Target Group ARN: {target_group_arn}"
        )

        return None
# =========================================================
# Generic CloudWatch Metric Function
# =========================================================

def get_metric(
    namespace,
    metric_name,
    dimensions,
    statistic="Sum",
    time_window=None,
):
    """
    Retrieve the latest CloudWatch metric.

    time_window (utils/time_window.py): the Single Resource
    Investigation custom window - None (the default) keeps the
    existing fixed "previous METRIC_LOOKBACK_MINUTES" behavior.

    Returns:
        float or int - 0 when the call succeeded but returned no
        datapoints (a real, confirmed "nothing happened in this
        window", e.g. HTTPCode_ELB_5XX_Count with no errors). None when
        the call itself failed (issue #9) - a throttled/denied/erroring
        API call used to also return 0 here, making a collection
        failure indistinguishable from a confirmed-zero error count in
        the report; None is never mistaken for "confirmed zero"
        downstream the way 0 was.
    """

    try:
        if time_window is not None:
            end_time = time_window.end
            start_time = time_window.start
        else:
            end_time = datetime.now(UTC)
            start_time = end_time - timedelta(minutes=METRIC_LOOKBACK_MINUTES)
        response = cloudwatch.get_metric_statistics(
            Namespace=namespace,
            MetricName=metric_name,
            Dimensions=dimensions,
            StartTime=start_time,
            EndTime=end_time,
            Period=300,
            Statistics=[statistic]
        )

        datapoints = response["Datapoints"]

        if not datapoints:
            return 0

        latest = max(
            datapoints,
            key=lambda x: x["Timestamp"]
        )

        return round(
            latest[statistic],
            2
        )

    except Exception as e:

        logger.error(
            f"{metric_name}: {str(e)}"
        )

        return None


# =========================================================
# Generic CloudWatch Metric Statistics (trend-aware)
# =========================================================
# Only RequestCount, TargetResponseTime, HTTPCode_Target_4XX/5XX_Count and
# Healthy/UnHealthyHostCount get trend stats, per the metrics this
# collector is asked to track trends for - the ELB-level 4XX/5XX counts
# (get_elb_4xx/get_elb_5xx below) keep using get_metric() above, unchanged.

def get_metric_datapoints(
    namespace,
    metric_name,
    dimensions,
    statistic="Sum",
    time_window=None,
):
    """Fetches the previous METRIC_TREND_LOOKBACK_MINUTES of a metric at
    METRIC_TREND_PERIOD_SECONDS granularity - or time_window instead,
    when given (Single Resource Investigation's custom window). Exists
    only for this call - only the statistical summary (get_metric_stats,
    below) is ever persisted, same as every other collector value in
    output/raw/.

    Shared implementation (issue #14): see utils/metric_stats.py's
    fetch_metric_datapoints() - cloudwatch.py/autoscaling.py carried
    their own copies of this exact logic."""

    lookback_minutes, period_seconds, end_time = resolve_cloudwatch_args(
        time_window, METRIC_TREND_LOOKBACK_MINUTES, METRIC_TREND_PERIOD_SECONDS
    )

    return fetch_metric_datapoints(
        cloudwatch, namespace, metric_name, dimensions, statistic,
        lookback_minutes, period_seconds, logger=logger, end_time=end_time,
    )


def get_metric_stats(
    namespace,
    metric_name,
    dimensions,
    alarm_lookup,
    statistic="Sum",
    unit="Count",
    time_window=None,
):
    """One CloudWatch call -> (latest_value, telemetry_payload).

    time_window: see get_metric_datapoints()'s docstring above.

    Shared implementation (issue #14): see utils/metric_stats.py's
    fetch_metric_stats(). TH is never hardcoded: alarm_lookup.
    find_threshold() is queried with this exact same namespace/
    metric_name/dimensions used to fetch the datapoints, and only
    returns a value when a real CloudWatch Alarm matches it.

    Both are None/None when there was no data in the window - callers
    should degrade gracefully."""

    lookback_minutes, period_seconds, end_time = resolve_cloudwatch_args(
        time_window, METRIC_TREND_LOOKBACK_MINUTES, METRIC_TREND_PERIOD_SECONDS
    )

    return fetch_metric_stats(
        cloudwatch, namespace, metric_name, dimensions, alarm_lookup, statistic, unit,
        lookback_minutes, period_seconds, logger=logger, end_time=end_time,
    )
# =========================================================
# Build ALB CloudWatch Dimensions
# =========================================================

def build_alb_dimensions(lb_dimension):

    return [
        {
            "Name": "LoadBalancer",
            "Value": lb_dimension
        }
    ]
# =========================================================
# Request Count
# =========================================================

def get_request_count_stats(lb_dimension, alarm_lookup, time_window=None):

    return get_metric_stats(
        namespace="AWS/ApplicationELB",
        metric_name="RequestCount",
        dimensions=build_alb_dimensions(
            lb_dimension
        ),
        alarm_lookup=alarm_lookup,
        unit="Count",
        time_window=time_window,
    )
# =========================================================
# Target Response Time
# =========================================================

def get_target_response_time_stats(lb_dimension, alarm_lookup, time_window=None):

    return get_metric_stats(
        namespace="AWS/ApplicationELB",
        metric_name="TargetResponseTime",
        dimensions=build_alb_dimensions(
            lb_dimension
        ),
        alarm_lookup=alarm_lookup,
        statistic="Average",
        unit="Seconds",
        time_window=time_window,
    )
# =========================================================
# ELB 4XX Errors
# =========================================================

def get_elb_4xx(lb_dimension, time_window=None):

    return get_metric(
        namespace="AWS/ApplicationELB",
        metric_name="HTTPCode_ELB_4XX_Count",
        dimensions=build_alb_dimensions(
            lb_dimension
        ),
        time_window=time_window,
    )
# =========================================================
# ELB 5XX Errors
# =========================================================

def get_elb_5xx(lb_dimension, time_window=None):

    return get_metric(
        namespace="AWS/ApplicationELB",
        metric_name="HTTPCode_ELB_5XX_Count",
        dimensions=build_alb_dimensions(
            lb_dimension
        ),
        time_window=time_window,
    )
# =========================================================
# Target 4XX Errors
# =========================================================

def get_target_4xx_stats(lb_dimension, alarm_lookup, time_window=None):

    return get_metric_stats(
        namespace="AWS/ApplicationELB",
        metric_name="HTTPCode_Target_4XX_Count",
        dimensions=build_alb_dimensions(
            lb_dimension
        ),
        alarm_lookup=alarm_lookup,
        unit="Count",
        time_window=time_window,
    )
# =========================================================
# Target 5XX Errors
# =========================================================

def get_target_5xx_stats(lb_dimension, alarm_lookup, time_window=None):

    return get_metric_stats(
        namespace="AWS/ApplicationELB",
        metric_name="HTTPCode_Target_5XX_Count",
        dimensions=build_alb_dimensions(
            lb_dimension
        ),
        alarm_lookup=alarm_lookup,
        unit="Count",
        time_window=time_window,
    )
# =========================================================
# Healthy Host Count
# =========================================================

def get_healthy_host_count_stats(
    lb_dimension,
    tg_dimension,
    alarm_lookup,
    time_window=None,
):

    return get_metric_stats(
        namespace="AWS/ApplicationELB",
        metric_name="HealthyHostCount",
        dimensions=[
            {
                "Name": "LoadBalancer",
                "Value": lb_dimension
            },
            {
                "Name": "TargetGroup",
                "Value": tg_dimension
            }
        ],
        alarm_lookup=alarm_lookup,
        statistic="Average",
        unit="Count",
        time_window=time_window,
    )
# =========================================================
# Unhealthy Host Count
# =========================================================

def get_unhealthy_host_count_stats(
    lb_dimension,
    tg_dimension,
    alarm_lookup,
    time_window=None,
):

    return get_metric_stats(
        namespace="AWS/ApplicationELB",
        metric_name="UnHealthyHostCount",
        dimensions=[
            {
                "Name": "LoadBalancer",
                "Value": lb_dimension
            },
            {
                "Name": "TargetGroup",
                "Value": tg_dimension
            }
        ],
        alarm_lookup=alarm_lookup,
        statistic="Average",
        unit="Count",
        time_window=time_window,
    )# =========================================================
# Main Function
# =========================================================

def main(alarm_lookup=None, resource_id=None, time_window=None):

    logger.info("Starting ALB Collector...")

    albs = discover_load_balancers()

    if not albs:

        print("No Application Load Balancers Found.")

        # Must still overwrite alb.json for this run - otherwise a
        # previous run's alb.json (possibly containing real ALBs) would
        # silently remain on disk and get reloaded by context_builder.py
        # as if it were current.
        write_json(
            "alb.json",
            {
                "collector": "alb",
                "timestamp": datetime.now(UTC).isoformat(),
                "requested_time_window": time_window.to_dict() if time_window else None,
                "resources": []
            }
        )

        print("\nALB JSON report generated successfully.")

        return

    # One describe_alarms() call for this entire investigation run,
    # shared across cloudwatch/alb/autoscaling (issue #10) - see
    # collector/cloudwatch.py::main()'s comment for why alarm_lookup is
    # now a parameter instead of always building its own here.
    if alarm_lookup is None:
        alarm_lookup = AlarmLookup(cloudwatch)

    alb_output = []

    for alb in albs:

        print("\n" + "=" * 70)

        print(f"ALB Name      : {alb['LoadBalancerName']}")
        print(f"DNS Name      : {alb['DNSName']}")
        print(f"Scheme        : {alb['Scheme']}")
        print(f"State         : {alb['State']['Code']}")
        print(f"VPC ID        : {alb['VpcId']}")

        # issue #10: when this run is scoped to a single resource (see
        # api/investigation_manager.py::_execute_resource) and this ALB
        # isn't the target, skip its (and every one of its target
        # groups') CloudWatch calls entirely and emit an identity-only
        # skeleton instead - a single-resource investigation used to pay
        # for every ALB's full metrics even when only one resource was
        # ever going to be analyzed. The skeleton still carries this
        # ALB's name so context_builder.py's resource index / stale-
        # context-file pruning (ContextBuilder.run_for_resource()'s
        # docstring) keeps working; that method only ever saves the one
        # target resource's context anyway.
        if resource_id is not None and alb["LoadBalancerName"] != resource_id:

            alb_output.append({
                "alb_name": alb["LoadBalancerName"],
                "dns_name": alb["DNSName"],
                "scheme": alb["Scheme"],
                "state": alb["State"]["Code"],
                "vpc_id": alb["VpcId"],
                "metrics": {
                    "request_count": None,
                    "response_time": None,
                    "elb_4xx": None,
                    "elb_5xx": None,
                    "target_4xx": None,
                    "target_5xx": None,
                },
                "target_groups": [],
                "MetricTrends": {},
            })

            continue

        lb_dimension = get_alb_dimension(
            alb["LoadBalancerArn"]
        )

        request_count, request_count_payload = get_request_count_stats(lb_dimension, alarm_lookup, time_window=time_window)
        response_time, response_time_payload = get_target_response_time_stats(lb_dimension, alarm_lookup, time_window=time_window)
        elb_4xx = get_elb_4xx(lb_dimension, time_window=time_window)
        elb_5xx = get_elb_5xx(lb_dimension, time_window=time_window)
        target_4xx, target_4xx_payload = get_target_4xx_stats(lb_dimension, alarm_lookup, time_window=time_window)
        target_5xx, target_5xx_payload = get_target_5xx_stats(lb_dimension, alarm_lookup, time_window=time_window)

        # issue #9: previously coalesced to 0 here, which threw away
        # get_metric_stats()'s own None-on-no-data/failure signal before
        # it ever reached the report - a collection failure and a
        # confirmed zero looked identical. Left as None (or a real
        # number) all the way into alb_output/alb.json; every downstream
        # reader (dashboard_export.py, report_viewer.py's format_number/
        # _metric_text) already renders a missing metric as "-" rather
        # than crashing on it.

        alb_metric_trends = {}
        for key, payload in (
            ("RequestCount", request_count_payload),
            ("TargetResponseTime", response_time_payload),
            ("HTTPCode_Target_4XX_Count", target_4xx_payload),
            ("HTTPCode_Target_5XX_Count", target_5xx_payload),
        ):
            if payload:
                alb_metric_trends[key] = payload

        print("\nCloudWatch Metrics")
        print("-" * 70)

        print(f"Request Count : {request_count}")
        print(f"Response Time : {response_time} sec")
        print(f"ELB 4XX       : {elb_4xx}")
        print(f"ELB 5XX       : {elb_5xx}")
        print(f"Target 4XX    : {target_4xx}")
        print(f"Target 5XX    : {target_5xx}")

        target_groups = discover_target_groups(
            alb["LoadBalancerArn"]
        )

        tg_output = []

        for tg in target_groups:

            print("\n" + "-" * 70)

            print(f"Target Group  : {tg['TargetGroupName']}")
            print(f"Protocol      : {tg['Protocol']}")
            print(f"Port          : {tg['Port']}")
            print(f"Health Path   : {tg['HealthCheckPath']}")

            tg_dimension = get_target_group_dimension(
                tg["TargetGroupArn"]
            )

            healthy, healthy_payload = get_healthy_host_count_stats(
                lb_dimension,
                tg_dimension,
                alarm_lookup,
                time_window=time_window,
            )

            unhealthy, unhealthy_payload = get_unhealthy_host_count_stats(
                lb_dimension,
                tg_dimension,
                alarm_lookup,
                time_window=time_window,
            )

            # issue #9: left as None-capable rather than coalesced to 0
            # here - see the request_count/response_time/target_4xx/
            # target_5xx comment above main() for why; a confirmed "0
            # healthy hosts" (real outage) must stay distinguishable
            # from "CloudWatch call failed" (unknown), not collapsed
            # into the same value.

            tg_metric_trends = {}
            for key, payload in (
                ("HealthyHostCount", healthy_payload),
                ("UnHealthyHostCount", unhealthy_payload),
            ):
                if payload:
                    tg_metric_trends[key] = payload

            print(f"Healthy Hosts : {healthy}")
            print(f"Unhealthy     : {unhealthy}")

            targets = discover_target_health(
                tg["TargetGroupArn"]
            )

            print("\nRegistered Targets")

            for target in targets:

                print(
                    f"Instance : {target['instance_id']} | "
                    f"Port : {target['port']} | "
                    f"Health : {target['health']}"
                )

            tg_output.append({

                "target_group_name": tg["TargetGroupName"],

                "protocol": tg["Protocol"],

                "port": tg["Port"],

                "health_check_path": tg["HealthCheckPath"],

                "healthy_hosts": healthy,

                "unhealthy_hosts": unhealthy,

                "targets": targets,

                "MetricTrends": tg_metric_trends,

            })

        alb_output.append({

            "alb_name": alb["LoadBalancerName"],

            "dns_name": alb["DNSName"],

            "scheme": alb["Scheme"],

            "state": alb["State"]["Code"],

            "vpc_id": alb["VpcId"],

            "metrics": {

                "request_count": request_count,

                "response_time": response_time,

                "elb_4xx": elb_4xx,

                "elb_5xx": elb_5xx,

                "target_4xx": target_4xx,

                "target_5xx": target_5xx

            },

            "target_groups": tg_output,

            "MetricTrends": alb_metric_trends,

        })

    write_json(

        "alb.json",

        {

            "collector": "alb",
            "timestamp": datetime.now(UTC).isoformat(),
            "requested_time_window": time_window.to_dict() if time_window else None,

            "resources": alb_output

        }

    )

    print("\nALB JSON report generated successfully.")


# =========================================================
# Entry Point
# =========================================================

if __name__ == "__main__":
    main()
