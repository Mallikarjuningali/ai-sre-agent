"""
RemediationService (dashboard client) — triggers the optional Remediation
actions feature's propose/approve/reject lifecycle for a completed
investigation report and reads back its persisted audit-trail history.
Mirrors dashboard/services/log_investigation_service.py's exact shape
(same Backend ABC pattern, same async job-polling convention for the two
AWS-facing steps) - this is the first service in this codebase whose
backend calls can mutate real AWS state, which is why approve() is the
only one of the three lifecycle steps that requires a server-persisted
"proposed" proposal_id to act on, never free-form input from this client.

Contract:

    POST /investigation/{investigation_id}/remediation/propose
      request:  (no body)
      response: { "job_id": "...", "status": "QUEUED" }

    POST /investigation/{investigation_id}/remediation/{proposal_id}/approve
      request:  (no body)
      response: { "job_id": "...", "status": "QUEUED" }

    GET /investigation/{investigation_id}/remediation/jobs/{job_id}
      response: { "job_id", "status": "QUEUED|RUNNING|COMPLETED|FAILED",
                  "result": {...} | None, "error": "..." | None,
                  "error_status": int | None }
      Shared poll target for BOTH propose and approve jobs - "result" is
      the proposal record either way (status "proposed" after a propose
      job, "executed"/"execution_failed" after an approve job).

    POST /investigation/{investigation_id}/remediation/{proposal_id}/reject
      request:  (no body)
      response: the updated proposal record (status "rejected") -
                synchronous, no AWS call, no job to poll.

    GET /investigation/{investigation_id}/remediation
      response: { "investigation_id", "proposals": [ {...}, ... ] } -
                the full append-only history for this investigation,
                empty list if nothing has ever been proposed.

investigation_id is built by the caller as f"{run_id}__{resource_id}" -
the same shape dashboard/components/views/report_viewer.py already
derives for Log Investigation/Follow-Up Q&A.
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from .config import AppConfig
from .rest_backend import RestBackendBase


class RemediationActionError(Exception):
    """Raised when a remediation action cannot reach a backend, or the
    backend rejects it (not found/superseded, unsupported resource type,
    invalid proposal state, AWS/Gemini unavailable) - the HTTP status/
    detail is folded into the message so the UI can show it directly."""


class RemediationBackend(ABC):
    @abstractmethod
    def start_propose(self, investigation_id: str) -> dict:
        """Start the propose step. Returns {job_id, status}."""

    @abstractmethod
    def get_job_status(self, investigation_id: str, job_id: str) -> dict | None:
        """Poll a propose or approve job. Returns None if the backend has
        nothing for this job_id yet."""

    @abstractmethod
    def start_approve(self, investigation_id: str, proposal_id: str) -> dict:
        """Start the approve-and-execute step for an existing "proposed"
        proposal_id. Returns {job_id, status}."""

    @abstractmethod
    def reject(self, investigation_id: str, proposal_id: str) -> dict:
        """Marks a "proposed" proposal_id rejected. Synchronous - no AWS
        call. Returns the updated proposal record."""

    @abstractmethod
    def get_history(self, investigation_id: str) -> dict:
        """Returns {"investigation_id", "proposals": [...]} - the full
        audit trail, or an empty list if nothing has ever been proposed."""


class UnavailableRemediationBackend(RemediationBackend):
    """Local/S3 data sources have no live endpoint to propose/approve/
    reject a remediation through."""

    _MESSAGE = "Remediation actions require a REST backend. Configure one on the Settings page."

    def start_propose(self, investigation_id: str) -> dict:
        raise RemediationActionError(self._MESSAGE)

    def get_job_status(self, investigation_id: str, job_id: str) -> dict | None:
        return None

    def start_approve(self, investigation_id: str, proposal_id: str) -> dict:
        raise RemediationActionError(self._MESSAGE)

    def reject(self, investigation_id: str, proposal_id: str) -> dict:
        raise RemediationActionError(self._MESSAGE)

    def get_history(self, investigation_id: str) -> dict:
        # Reading prior history is harmless to no-op when there's no live
        # backend - "nothing proposed yet" is the honest answer, not an
        # error, since local/S3 mode never had any to begin with.
        return {"investigation_id": investigation_id, "proposals": []}


class RestRemediationBackend(RemediationBackend, RestBackendBase):
    """Calls the real backend endpoints."""

    def start_propose(self, investigation_id: str) -> dict:
        import requests

        url = f"{self._base_url}/investigation/{investigation_id}/remediation/propose"
        try:
            response = requests.post(url, headers=self._headers(), timeout=15)
            if response.status_code >= 400:
                detail = response.json().get("detail") if response.headers.get("content-type", "").startswith("application/json") else response.text
                raise RemediationActionError(str(detail) if detail else f"Remediation proposal request failed ({response.status_code}).")
            return response.json()
        except RemediationActionError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface as RemediationActionError to callers
            raise RemediationActionError(f"Failed to POST {url}: {exc}") from exc

    def get_job_status(self, investigation_id: str, job_id: str) -> dict | None:
        import requests

        url = f"{self._base_url}/investigation/{investigation_id}/remediation/jobs/{job_id}"
        try:
            response = requests.get(url, headers=self._headers(), timeout=10)
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json()
        except Exception as exc:  # noqa: BLE001
            raise RemediationActionError(f"Failed to GET {url}: {exc}") from exc

    def start_approve(self, investigation_id: str, proposal_id: str) -> dict:
        import requests

        url = f"{self._base_url}/investigation/{investigation_id}/remediation/{proposal_id}/approve"
        try:
            response = requests.post(url, headers=self._headers(), timeout=15)
            if response.status_code >= 400:
                detail = response.json().get("detail") if response.headers.get("content-type", "").startswith("application/json") else response.text
                raise RemediationActionError(str(detail) if detail else f"Remediation approval request failed ({response.status_code}).")
            return response.json()
        except RemediationActionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise RemediationActionError(f"Failed to POST {url}: {exc}") from exc

    def reject(self, investigation_id: str, proposal_id: str) -> dict:
        import requests

        url = f"{self._base_url}/investigation/{investigation_id}/remediation/{proposal_id}/reject"
        try:
            response = requests.post(url, headers=self._headers(), timeout=15)
            if response.status_code >= 400:
                detail = response.json().get("detail") if response.headers.get("content-type", "").startswith("application/json") else response.text
                raise RemediationActionError(str(detail) if detail else f"Remediation rejection request failed ({response.status_code}).")
            return response.json()
        except RemediationActionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise RemediationActionError(f"Failed to POST {url}: {exc}") from exc

    def get_history(self, investigation_id: str) -> dict:
        import requests

        url = f"{self._base_url}/investigation/{investigation_id}/remediation"
        try:
            response = requests.get(url, headers=self._headers(), timeout=15)
            if response.status_code == 404:
                return {"investigation_id": investigation_id, "proposals": []}
            response.raise_for_status()
            return response.json()
        except Exception as exc:  # noqa: BLE001
            raise RemediationActionError(f"Failed to GET {url}: {exc}") from exc


def get_remediation_backend(config: AppConfig) -> RemediationBackend:
    """Factory: mirrors get_log_investigation_backend()/
    get_follow_up_backend() - the single switch point."""
    if config.data_source_type == "rest" and config.rest_base_url:
        return RestRemediationBackend(base_url=config.rest_base_url, api_key=config.rest_api_key)
    return UnavailableRemediationBackend()


class RemediationService:
    def __init__(self, backend: RemediationBackend):
        self._backend = backend

    @property
    def is_live(self) -> bool:
        return isinstance(self._backend, RestRemediationBackend)

    def start_propose(self, investigation_id: str) -> dict:
        return self._backend.start_propose(investigation_id)

    def get_job_status(self, investigation_id: str, job_id: str) -> dict | None:
        return self._backend.get_job_status(investigation_id, job_id)

    def start_approve(self, investigation_id: str, proposal_id: str) -> dict:
        return self._backend.start_approve(investigation_id, proposal_id)

    def reject(self, investigation_id: str, proposal_id: str) -> dict:
        return self._backend.reject(investigation_id, proposal_id)

    def get_history(self, investigation_id: str) -> dict:
        return self._backend.get_history(investigation_id)
