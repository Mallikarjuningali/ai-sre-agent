"""
LogInvestigationService (dashboard client) — triggers the optional Log
Investigation stage for a completed investigation report and reads back
its persisted result. Completely separate from Cost Explorer and from
FollowUpService (own routes, own output directory, own manager).

Like FollowUpService/InvestigationService/ResourceDiscoveryService, this
is a *write-ish/live* action (it triggers real AWS + Gemini calls
server-side), so it goes through a Backend ABC (local/S3 data sources
have nothing to POST to), never a direct boto3/Gemini call from the
dashboard itself. See services/CONTRACT.md.

Async (issue #8): triggering a log investigation is a start/poll action,
exactly like InvestigationService's start_resource_investigation()/
get_run_status() - the backend's ~90s AWS-logs-fetch + Gemini call runs on
its own thread server-side, not inside the POST request, so
start_investigate() returns a job_id almost instantly and
get_job_status() polls it. This replaced a single blocking investigate()
call that used to hold the connection open for the full ~90s.

Contract:

    POST /investigation/{investigation_id}/logs
      request:  (no body)
      response: { "job_id": "...", "status": "QUEUED" }

    GET /investigation/{investigation_id}/logs/jobs/{job_id}
      response: { "job_id", "status": "QUEUED|RUNNING|COMPLETED|FAILED",
                  "result": {...} | None,       # present once COMPLETED
                  "error": "..." | None, "error_status": int | None }
      "result" (once COMPLETED) is the structured investigation result:
      { "investigation_id", "resource_id", "resource_type",
      "evidence_package": {...}, "analysis": {...} }. "error_status"
      (once FAILED) is the same HTTP status code the old synchronous
      endpoint used to raise for that condition.

    GET /investigation/{investigation_id}/logs
      response: { "investigation_id", "investigated": bool, ... } -
                  investigated is false (with no other keys) if
                  "Investigate Logs" has never been clicked for this
                  investigation - not an error.

investigation_id is built by the caller as f"{run_id}__{resource_id}" -
the exact same shape/derivation FollowUpService already uses, both values
the Report Viewer already has in scope for a rendered report.
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from .config import AppConfig
from .rest_backend import RestBackendBase


class LogInvestigationActionError(Exception):
    """Raised when a log investigation cannot reach a backend, or the
    backend rejects it (investigation not found/superseded, unsupported
    resource type, AWS/Gemini unavailable) - the HTTP status/detail is
    folded into the message so the UI can show it directly."""


class LogInvestigationBackend(ABC):
    @abstractmethod
    def start_investigate(self, investigation_id: str) -> dict:
        """Start the log investigation. Returns {job_id, status}."""

    @abstractmethod
    def get_job_status(self, investigation_id: str, job_id: str) -> dict | None:
        """Poll the job. Returns None if the backend has nothing for this
        job_id yet."""

    @abstractmethod
    def get_results(self, investigation_id: str) -> dict:
        """Returns the existing result for this investigation, or
        {"investigated": False} if none exists yet."""


class UnavailableLogInvestigationBackend(LogInvestigationBackend):
    """Local/S3 data sources have no live endpoint to trigger a log
    investigation through."""

    _MESSAGE = "Log investigation requires a REST backend. Configure one on the Settings page."

    def start_investigate(self, investigation_id: str) -> dict:
        raise LogInvestigationActionError(self._MESSAGE)

    def get_job_status(self, investigation_id: str, job_id: str) -> dict | None:
        return None

    def get_results(self, investigation_id: str) -> dict:
        # Reading a prior result is harmless to no-op when there's no
        # live backend - "not yet investigated" is the honest answer,
        # not an error, since local/S3 mode never had one to begin with.
        return {"investigation_id": investigation_id, "investigated": False}


class RestLogInvestigationBackend(LogInvestigationBackend, RestBackendBase):
    """Calls the real backend endpoints."""

    def start_investigate(self, investigation_id: str) -> dict:
        import requests

        url = f"{self._base_url}/investigation/{investigation_id}/logs"
        try:
            # Starting the job is now just a thread spawn server-side, not
            # the AWS-logs-fetch + Gemini call itself - a short timeout is
            # enough.
            response = requests.post(url, headers=self._headers(), timeout=15)
            if response.status_code >= 400:
                detail = response.json().get("detail") if response.headers.get("content-type", "").startswith("application/json") else response.text
                raise LogInvestigationActionError(str(detail) if detail else f"Log investigation request failed ({response.status_code}).")
            return response.json()
        except LogInvestigationActionError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface as LogInvestigationActionError to callers
            raise LogInvestigationActionError(f"Failed to POST {url}: {exc}") from exc

    def get_job_status(self, investigation_id: str, job_id: str) -> dict | None:
        import requests

        url = f"{self._base_url}/investigation/{investigation_id}/logs/jobs/{job_id}"
        try:
            response = requests.get(url, headers=self._headers(), timeout=10)
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json()
        except Exception as exc:  # noqa: BLE001
            raise LogInvestigationActionError(f"Failed to GET {url}: {exc}") from exc

    def get_results(self, investigation_id: str) -> dict:
        import requests

        url = f"{self._base_url}/investigation/{investigation_id}/logs"
        try:
            response = requests.get(url, headers=self._headers(), timeout=15)
            if response.status_code == 404:
                return {"investigation_id": investigation_id, "investigated": False}
            response.raise_for_status()
            return response.json()
        except Exception as exc:  # noqa: BLE001
            raise LogInvestigationActionError(f"Failed to GET {url}: {exc}") from exc


def get_log_investigation_backend(config: AppConfig) -> LogInvestigationBackend:
    """Factory: mirrors get_follow_up_backend()/get_investigation_backend()/
    get_cost_explorer_backend() - the single switch point."""
    if config.data_source_type == "rest" and config.rest_base_url:
        return RestLogInvestigationBackend(base_url=config.rest_base_url, api_key=config.rest_api_key)
    return UnavailableLogInvestigationBackend()


class LogInvestigationService:
    def __init__(self, backend: LogInvestigationBackend):
        self._backend = backend

    @property
    def is_live(self) -> bool:
        return isinstance(self._backend, RestLogInvestigationBackend)

    def start_investigate(self, investigation_id: str) -> dict:
        return self._backend.start_investigate(investigation_id)

    def get_job_status(self, investigation_id: str, job_id: str) -> dict | None:
        return self._backend.get_job_status(investigation_id, job_id)

    def get_results(self, investigation_id: str) -> dict:
        return self._backend.get_results(investigation_id)
