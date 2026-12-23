"""
=========================================================
AI SRE AGENT

Main Entry Point

Execution Flow

1. Collect AWS Infrastructure Data
2. Build AI Context
3. Run AI Investigation
4. Generate Reports
5. Export Dashboard Feed

Author : Mallikarjun
=========================================================
"""

from collector.cloudwatch import main as cloudwatch_collector
from collector.alb import main as alb_collector
from collector.autoscaling import main as autoscaling_collector
from collector.cloudtrail import main as cloudtrail_collector

from analyzer.analyzer import Analyzer

from utils.alarm_lookup import AlarmLookup
from utils.aws_clients import get_cloudwatch_client
from utils.logger import get_logger

logger = get_logger("Main")


def _run_collector_isolated(name, collector_main, *args, **kwargs):
    """Isolates one collector's failure from the rest (issue #9) - see
    api/investigation_manager.py::InvestigationManager._run_collector_
    isolated() for the full rationale; duplicated here in plain-function
    form since this module has no class to hang a shared method off."""
    try:
        collector_main(*args, **kwargs)
    except Exception as exc:
        logger.error(f"{name} collector failed - continuing with the others")
        logger.exception(exc)


def run_collectors():

    logger.info("====================================================")
    logger.info("Running AWS Collectors")
    logger.info("====================================================")

    # One describe_alarms() call for this entire run, shared across
    # cloudwatch/alb/autoscaling (issue #10) - see
    # api/investigation_manager.py::InvestigationManager.
    # _shared_alarm_lookup() for the full rationale.
    alarm_lookup = AlarmLookup(get_cloudwatch_client())

    _run_collector_isolated("cloudwatch", cloudwatch_collector, alarm_lookup=alarm_lookup)

    _run_collector_isolated("alb", alb_collector, alarm_lookup=alarm_lookup)

    _run_collector_isolated("autoscaling", autoscaling_collector, alarm_lookup=alarm_lookup)

    _run_collector_isolated("cloudtrail", cloudtrail_collector)

    logger.info("====================================================")
    logger.info("Collectors Completed Successfully")
    logger.info("====================================================")


def main():

    logger.info("====================================================")
    logger.info("AI SRE Agent Started")
    logger.info("====================================================")

    # Step 1
    run_collectors()

    # Step 2
    analyzer = Analyzer()
    analyzer.run_all()

    logger.info("====================================================")
    logger.info("AI SRE Agent Completed Successfully")
    logger.info("====================================================")


if __name__ == "__main__":
    main()
