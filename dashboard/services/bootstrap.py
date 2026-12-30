"""Wires config -> DataSource -> service instances for the app to consume."""
from __future__ import annotations

from dataclasses import dataclass

from .analytics_service import AnalyticsService
from .collector_service import CollectorService
from .config import AppConfig
from .cost_explorer_service import CostExplorerService, CostRefreshService, get_cost_explorer_backend
from .data_source import DataSource, get_data_source
from .execution_service import ExecutionService, get_execution_backend
from .follow_up_service import FollowUpService, get_follow_up_backend
from .history_service import HistoryService
from .investigation_service import InvestigationService, get_investigation_backend
from .log_investigation_service import LogInvestigationService, get_log_investigation_backend
from .remediation_service import RemediationService, get_remediation_backend
from .report_service import ReportService
from .resource_service import ResourceService
from .resource_discovery_service import ResourceDiscoveryService, get_resource_discovery_backend
from .run_command_service import RunCommandService, get_run_command_backend
from .summary_service import SummaryService


@dataclass
class Services:
    data_source: DataSource
    summary: SummaryService
    collector: CollectorService
    history: HistoryService
    report: ReportService
    analytics: AnalyticsService
    resource: ResourceService
    resource_discovery: ResourceDiscoveryService
    investigation: InvestigationService
    execution: ExecutionService
    cost_explorer: CostExplorerService
    cost_refresh: CostRefreshService
    follow_up: FollowUpService
    log_investigation: LogInvestigationService
    remediation: RemediationService
    run_command: RunCommandService


def build_services(config: AppConfig) -> Services:
    ds = get_data_source(config)
    ttl = config.refresh_interval_seconds
    return Services(
        data_source=ds,
        summary=SummaryService(ds, ttl),
        collector=CollectorService(ds, ttl),
        history=HistoryService(ds, ttl),
        report=ReportService(ds, ttl),
        analytics=AnalyticsService(ds, ttl),
        resource=ResourceService(ds, ttl),
        resource_discovery=ResourceDiscoveryService(get_resource_discovery_backend(config)),
        investigation=InvestigationService(get_investigation_backend(config)),
        execution=ExecutionService(get_execution_backend(config)),
        cost_explorer=CostExplorerService(ds, ttl),
        cost_refresh=CostRefreshService(get_cost_explorer_backend(config)),
        follow_up=FollowUpService(get_follow_up_backend(config)),
        log_investigation=LogInvestigationService(get_log_investigation_backend(config)),
        remediation=RemediationService(get_remediation_backend(config)),
        run_command=RunCommandService(get_run_command_backend(config)),
    )
