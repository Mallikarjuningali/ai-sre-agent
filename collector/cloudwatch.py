"""
=========================================================
AI SRE AGENT
Module  : CloudWatch Collector
File    : cloudwatch.py
Author  : Mallikarjun

Purpose
-------
Collect infrastructure metrics from AWS CloudWatch.

Metrics Collected
-----------------
1. CPU Utilization
2. Memory Usage
3. Disk Usage
4. Network In
5. Network Out
6. EC2 Status Checks
7. CloudWatch Alarms

Future Usage
------------
The collected metrics will be consumed by the
Correlation Engine and Gemini AI to generate
Root Cause Analysis (RCA).

Requirements
------------
- boto3
- IAM Role attached to EC2
- CloudWatch Agent installed on monitored EC2 instances
=========================================================
"""

# =========================================================
# Import Required Libraries
# =========================================================
import json

from datetime import datetime, UTC

from utils.writer import write_json
from utils.aws_clients import (
    get_cloudwatch_client,
    get_ec2_client
)
from utils.logger import get_logger
from utils.metric_stats import build_metric_payload, fetch_metric_datapoints, fetch_metric_stats
from utils.alarm_lookup import AlarmLookup
from utils.time_window import resolve_cloudwatch_args
from config.settings import METRIC_TREND_LOOKBACK_MINUTES, METRIC_TREND_PERIOD_SECONDS
# =========================================================
# Logger
# =========================================================

logger = get_logger(__name__)

# =========================================================
# AWS Clients
# =========================================================

ec2 = get_ec2_client()

cloudwatch = get_cloudwatch_client()

# =========================================================
# Generic CloudWatch Metric Functions
# =========================================================

def get_metric_datapoints(
    namespace,
    metric_name,
    dimensions,
    statistic="Average",
    time_window=None,
):
    """
    Fetches the previous METRIC_TREND_LOOKBACK_MINUTES of a metric at
    METRIC_TREND_PERIOD_SECONDS granularity - or, when time_window (a
    utils.time_window.TimeWindow) is given, that window instead, at a
    period select_period_seconds() picks to fit it. Single Resource
    Investigation's custom time-window feature; Full Investigation
    never passes one, so its behavior is unchanged.

    The returned list exists only for the duration of this call - only
    the compact telemetry payload built from it (get_metric_stats, below)
    is ever persisted, exactly like every other collector value in
    output/raw/.

    Shared implementation (issue #14): see utils/metric_stats.py's
    fetch_metric_datapoints() - this used to be its own copy that caught
    and discarded the CloudWatch exception with no logging at all,
    unlike alb.py's/autoscaling.py's own copies (which both log it); a
    failed call here used to fail completely silently.
    """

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
    statistic="Average",
    unit="Count",
    time_window=None,
):
    """
    One CloudWatch call -> (latest_value, telemetry_payload).

    time_window: see get_metric_datapoints()'s docstring above.

    Shared implementation (issue #14): see utils/metric_stats.py's
    fetch_metric_stats(). TH is never hardcoded: alarm_lookup.
    find_threshold() is queried with this exact same namespace/
    metric_name/dimensions used to fetch the datapoints, and only
    returns a value when a real CloudWatch Alarm matches it.

    Both latest/payload are None/None when there was no data in the
    window (e.g. CloudWatch Agent not installed) - callers should
    degrade gracefully, not fabricate a value.
    """

    lookback_minutes, period_seconds, end_time = resolve_cloudwatch_args(
        time_window, METRIC_TREND_LOOKBACK_MINUTES, METRIC_TREND_PERIOD_SECONDS
    )

    return fetch_metric_stats(
        cloudwatch, namespace, metric_name, dimensions, alarm_lookup, statistic, unit,
        lookback_minutes, period_seconds, logger=logger, end_time=end_time,
    )


# =========================================================
# Fetch EC2 Instances
# =========================================================

def get_instances():
    """
    Returns all EC2 instances.

    Paginates (issue #9): a single describe_instances() call returns at
    most ~1000 instances and silently truncates past that, with no error
    and no indication anything was missed - a fleet that grows past the
    page size would just quietly stop being fully investigated.
    """

    instances = []

    paginator = ec2.get_paginator("describe_instances")

    for page in paginator.paginate():

        for reservation in page["Reservations"]:

            for instance in reservation["Instances"]:

                instance_id = instance["InstanceId"]

                state = instance["State"]["Name"]

                private_ip = instance.get(
                    "PrivateIpAddress",
                    "N/A"
                )

                public_ip = instance.get(
                    "PublicIpAddress",
                    "N/A"
                )

                instance_name = "No Name"

                if "Tags" in instance:

                    for tag in instance["Tags"]:

                        if tag["Key"] == "Name":

                            instance_name = tag["Value"]

                instances.append({

                    "Name": instance_name,

                    "InstanceId": instance_id,

                    "State": state,

                    "PrivateIP": private_ip,

                    "PublicIP": public_ip

                })

    return instances


# =========================================================
# CPU Utilization
# =========================================================

def get_cpu_stats(instance_id, alarm_lookup, time_window=None):

    return get_metric_stats(

        namespace="AWS/EC2",

        metric_name="CPUUtilization",

        dimensions=[

            {
                "Name": "InstanceId",
                "Value": instance_id
            }

        ],

        alarm_lookup=alarm_lookup,
        unit="%",
        time_window=time_window,

    )


# =========================================================
# Memory Usage
# =========================================================

def get_memory_stats(instance_id, alarm_lookup, time_window=None):

    return get_metric_stats(

        namespace="CWAgent",

        metric_name="mem_used_percent",

        dimensions=[

            {
                "Name": "InstanceId",
                "Value": instance_id
            }

        ],

        alarm_lookup=alarm_lookup,
        unit="%",
        time_window=time_window,

    )
# =========================================================
# Discover Root Disk Dimensions
# =========================================================

def discover_root_disk_dimensions(instance_id):

    response = cloudwatch.list_metrics(
        Namespace="CWAgent",
        MetricName="disk_used_percent"
    )

    for metric in response["Metrics"]:

        dimensions = metric["Dimensions"]

        instance_match = False
        root_match = False

        for dim in dimensions:

            if dim["Name"] == "InstanceId" and dim["Value"] == instance_id:
                instance_match = True

            if dim["Name"] == "path" and dim["Value"] == "/":
                root_match = True

        if instance_match and root_match:
            return dimensions

    return None

# =========================================================
# Disk Usage
# =========================================================

def get_disk_stats(instance_id, alarm_lookup, time_window=None):
    """Returns ("CWAgent Not Installed", None) when the agent isn't
    reporting disk metrics at all (preserved exactly, same string as
    before this was made telemetry-aware), or (latest, payload)/(None,
    None) otherwise."""

    dimensions = discover_root_disk_dimensions(instance_id)

    if dimensions is None:
        return "CWAgent Not Installed", None

    return get_metric_stats(
        namespace="CWAgent",
        metric_name="disk_used_percent",
        dimensions=dimensions,
        alarm_lookup=alarm_lookup,
        unit="%",
        time_window=time_window,
    )

# =========================================================
# Network In
# =========================================================

def get_network_in_stats(instance_id, alarm_lookup, time_window=None):

    return get_metric_stats(

        namespace="AWS/EC2",

        metric_name="NetworkIn",

        dimensions=[

            {
                "Name": "InstanceId",
                "Value": instance_id
            }

        ],

        alarm_lookup=alarm_lookup,
        statistic="Sum",
        unit="Bytes",
        time_window=time_window,

    )


# =========================================================
# Network Out
# =========================================================

def get_network_out_stats(instance_id, alarm_lookup, time_window=None):

    return get_metric_stats(

        namespace="AWS/EC2",

        metric_name="NetworkOut",

        dimensions=[

            {
                "Name": "InstanceId",
                "Value": instance_id
            }

        ],

        alarm_lookup=alarm_lookup,
        statistic="Sum",
        unit="Bytes",
        time_window=time_window,

    )


# =========================================================
# EC2 Status Check
# =========================================================

def get_status_check_stats(instance_id, alarm_lookup, time_window=None):

    return get_metric_stats(

        namespace="AWS/EC2",

        metric_name="StatusCheckFailed",

        dimensions=[

            {
                "Name": "InstanceId",
                "Value": instance_id
            }

        ],

        alarm_lookup=alarm_lookup,
        statistic="Maximum",
        unit="Count",
        time_window=time_window,

    )


def status_check_label(latest_value):
    """PASS/FAILED/UNKNOWN - same derivation as before, reading the plain
    latest StatusCheckFailed value directly (0 or 1) rather than a stats
    dict, since build_metric_payload() no longer computes "latest"."""

    if latest_value is None:
        return "UNKNOWN"

    if latest_value == 0:
        return "PASS"

    return "FAILED"


# =========================================================
# CloudWatch Alarms
# =========================================================

def get_cloudwatch_alarms(alarm_lookup):
    """Thin wrapper over the shared AlarmLookup's already-fetched alarms -
    no independent describe_alarms() call here anymore. One source of
    truth for alarm discovery (see utils/alarm_lookup.py)."""

    return alarm_lookup.list_alarms()


# =========================================================
# Collect Metrics For One Instance
# =========================================================

def collect_instance_metrics(instance, alarm_lookup, time_window=None):
    """
    Fetches each metric's previous-hour window exactly once (get_*_stats
    functions above, each returning (latest, payload)) and derives both
    the existing "latest snapshot" fields (CPU/Memory/Disk/NetworkIn/
    NetworkOut/StatusCheck - unchanged shape, for backward compatibility
    with everything already reading them) and the new MetricTrends
    telemetry payloads from that same call, instead of fetching each
    metric twice.

    alarm_lookup is the single AlarmLookup built once in main() for this
    whole collector run - reused here for every metric so there is never
    more than one describe_alarms() call per run.

    time_window: Single Resource Investigation's custom window (see
    utils/time_window.py), forwarded unchanged to every get_*_stats()
    call below - None (Full Investigation, or no custom window given)
    means each keeps its own default "previous hour" behavior.

    Metrics unavailable in this window (e.g. CWAgent not installed) are
    simply left out of MetricTrends - "continue gracefully, include only
    what's available".
    """

    instance_id = instance["InstanceId"]

    cpu_latest, cpu_payload = get_cpu_stats(instance_id, alarm_lookup, time_window=time_window)
    memory_latest, memory_payload = get_memory_stats(instance_id, alarm_lookup, time_window=time_window)
    disk_latest, disk_payload = get_disk_stats(instance_id, alarm_lookup, time_window=time_window)
    network_in_latest, network_in_payload = get_network_in_stats(instance_id, alarm_lookup, time_window=time_window)
    network_out_latest, network_out_payload = get_network_out_stats(instance_id, alarm_lookup, time_window=time_window)
    status_check_latest, status_check_payload = get_status_check_stats(instance_id, alarm_lookup, time_window=time_window)

    metric_trends = {}
    for key, payload in (
        ("CPU", cpu_payload),
        ("Memory", memory_payload),
        ("Disk", disk_payload),
        ("NetworkIn", network_in_payload),
        ("NetworkOut", network_out_payload),
        ("StatusCheck", status_check_payload),
    ):
        if payload:
            metric_trends[key] = payload

    return {

        "Name": instance["Name"],

        "InstanceId": instance_id,

        "State": instance["State"],

        "PrivateIP": instance["PrivateIP"],

        "PublicIP": instance["PublicIP"],

        "CPU": cpu_latest,

        "Memory": memory_latest,

        "Disk": disk_latest,

        "NetworkIn": network_in_latest,

        "NetworkOut": network_out_latest,

        "StatusCheck": status_check_label(status_check_latest),

        "MetricTrends": metric_trends,

    }


# =========================================================
# Collect Entire CloudWatch Inventory
# =========================================================

def collect_cloudwatch_data(alarm_lookup, resource_id=None, time_window=None):
    """
    resource_id (issue #10): when given (a single-resource investigation
    - see api/investigation_manager.py::_execute_resource), every
    instance other than resource_id gets an identity-only skeleton entry
    instead of the usual 6 CloudWatch calls (CPU/Memory/Disk/NetworkIn/
    NetworkOut/StatusCheck) - a single-resource investigation used to
    pay the full fleet's CloudWatch bill even though only one instance
    was ever going to be analyzed. The skeleton still carries enough
    identity for context_builder.py's resource index / stale-context-file
    pruning (ContextBuilder.run_for_resource()'s docstring) to keep
    working exactly as before; that method only ever saves the one
    target resource's context anyway, so the other instances' None
    metrics are never read by anything downstream of this run.

    time_window: the Single Resource Investigation custom window (see
    utils/time_window.py). Only ever meaningful together with
    resource_id - the target instance's 6 metric calls use it instead
    of the default "previous hour"; skeleton instances never call
    CloudWatch at all, so it has no effect on them.
    """

    data = {

        "Timestamp": datetime.now(UTC).isoformat(),

        # The Single Resource Investigation custom window actually used
        # for this run, if any - persisted so a later, separate read of
        # this investigation (Log Investigation's own age cap) can know
        # the REAL requested window instead of reverse-engineering it
        # from a metric's own "HH:MM"-only H timestamps.
        "RequestedTimeWindow": time_window.to_dict() if time_window else None,

        "Instances": [],

        "Alarms": get_cloudwatch_alarms(alarm_lookup)

    }

    instances = get_instances()

    for instance in instances:

        if resource_id is not None and instance["InstanceId"] != resource_id:
            data["Instances"].append({
                "Name": instance["Name"],
                "InstanceId": instance["InstanceId"],
                "State": instance["State"],
                "PrivateIP": instance["PrivateIP"],
                "PublicIP": instance["PublicIP"],
                "CPU": None,
                "Memory": None,
                "Disk": None,
                "NetworkIn": None,
                "NetworkOut": None,
                "StatusCheck": None,
                "MetricTrends": {},
            })
            continue

        metrics = collect_instance_metrics(instance, alarm_lookup, time_window=time_window)

        data["Instances"].append(metrics)

    return data
# =========================================================
# Pretty Console Output
# =========================================================

def print_report(data):

    print("\n")
    print("=" * 70)
    print("               AI SRE AGENT - CLOUDWATCH REPORT")
    print("=" * 70)

    print(f"\nCollection Time : {data['Timestamp']}")

    print("\n")
    print("=" * 70)
    print("EC2 INSTANCES")
    print("=" * 70)

    for instance in data["Instances"]:

        print()

        print("-" * 60)
        print(f"Instance Name    : {instance['Name']}")
        print(f"Instance ID      : {instance['InstanceId']}")
        print(f"State            : {instance['State']}")
        print(f"Private IP       : {instance['PrivateIP']}")
        print(f"Public IP        : {instance['PublicIP']}")
        print(f"CPU (%)          : {instance['CPU']}")
        print(f"Memory (%)       : {instance['Memory']}")
        print(f"Disk (%)         : {instance['Disk']}")
        print(f"Network In       : {instance['NetworkIn']}")
        print(f"Network Out      : {instance['NetworkOut']}")
        print(f"Status Check     : {instance['StatusCheck']}")
        print("-" * 60)

    print("\n")
    print("=" * 70)
    print("CLOUDWATCH ALARMS")
    print("=" * 70)

    if len(data["Alarms"]) == 0:

        print("\nNo CloudWatch Alarms Found.\n")

    else:

        for alarm in data["Alarms"]:

            print()

            print("-" * 60)
            print(f"Alarm Name : {alarm['AlarmName']}")
            print(f"Metric     : {alarm['Metric']}")
            print(f"Namespace  : {alarm['Namespace']}")
            print(f"State      : {alarm['State']}")
            print(f"Reason     : {alarm['Reason']}")
            print("-" * 60)


# =========================================================
# Save JSON Report
# =========================================================
def save_json(data):

    write_json(
        "cloudwatch.json",
        {
            "collector": "cloudwatch",
            "timestamp": data["Timestamp"],
            "requested_time_window": data["RequestedTimeWindow"],
            "resources": data["Instances"]
        }
    )

    print("\nCloudWatch JSON report generated successfully.")
# =========================================================
# Main Function
# =========================================================

def main(alarm_lookup=None, resource_id=None, time_window=None):

    print("\nCollecting CloudWatch metrics...\n")

    # One describe_alarms() call for this entire investigation run,
    # shared across cloudwatch/alb/autoscaling (issue #10) - each of the
    # three collectors used to build its own AlarmLookup, fetching the
    # SAME account-wide alarm list 3 times per run despite each one's
    # own docstring claiming "once per run" (true only in isolation).
    # api/investigation_manager.py and main.py now build one and pass it
    # to all three; alarm_lookup=None (standalone/direct script use)
    # falls back to building it here, same as before.
    if alarm_lookup is None:
        alarm_lookup = AlarmLookup(cloudwatch)

    # resource_id (issue #10): forwarded to collect_cloudwatch_data() -
    # see its own docstring for why this scopes the expensive per-
    # instance metric calls down to just this one instance. time_window
    # (utils/time_window.py): the Single Resource Investigation custom
    # window, None otherwise - see collect_cloudwatch_data()'s docstring.
    data = collect_cloudwatch_data(alarm_lookup, resource_id=resource_id, time_window=time_window)

    print_report(data)

    save_json(data)


# =========================================================
# Program Entry Point
# =========================================================

if __name__ == "__main__":
    main()
