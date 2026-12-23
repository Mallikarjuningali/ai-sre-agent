"""
FollowUpService (dashboard client) — asks evidence-grounded follow-up
questions about a completed investigation report and reads back its
conversation. Completely separate from Cost Explorer.

Like InvestigationService/CostRefreshService/ResourceDiscoveryService, this
is a *write-ish/live* action (it triggers a real Gemini call server-side),
so it goes through a Backend ABC (local/S3 data sources have nothing to
POST to), never a direct boto3/Gemini call from the dashboard itself. See
services/CONTRACT.md.

Async (issue #8): asking a question is a start/poll action, exactly like
InvestigationService's start_resource_investigation()/get_run_status() -
the backend's ~60s Gemini call runs on its own thread server-side, not
inside the POST request, so start_ask() returns a job_id almost instantly
and get_ask_status() polls it. This replaced a single blocking ask() call
that used to hold the connection open for the full ~60s.

Contract:

    POST /investigation/{investigation_id}/follow-up
      request:  { "question": "..." }
      response: { "job_id": "...", "status": "QUEUED" }

    GET /investigation/{investigation_id}/follow-up/jobs/{job_id}
      response: { "job_id", "status": "QUEUED|RUNNING|COMPLETED|FAILED",
                  "result": {...} | None,       # present once COMPLETED
                  "error": "..." | None, "error_status": int | None }
      "result" (once COMPLETED) is the structured answer dict: { "answer",
      "confidence", "evidence_used": [...], "uncertainties": [...],
      "follow_up_needed": bool }. "error_status" (once FAILED) is the same
      HTTP status code the old synchronous endpoint used to raise for that
      condition (404 not found, 409 superseded, 400 bad question, 503
      Gemini unavailable), so existing status-code-based handling upstream
      still applies.

    GET /investigation/{investigation_id}/follow-up
      response: { "investigation_id", "conversation": [ {role, content,
                  timestamp, ...}, ... ] } (conversation is [] if no
                  follow-up question has been asked yet - not an error)

investigation_id is built by the caller as f"{run_id}__{resource_id}" -
both values the Report Viewer already has in scope for a rendered report.
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from .config import AppConfig
from .rest_backend import RestBackendBase


class FollowUpActionError(Exception):
    """Raised when a follow-up question cannot reach a backend, or the
    backend rejects it (investigation not found/superseded, bad question,
    Gemini unavailable) - the HTTP status/detail is folded into the
    message so the UI can show it directly."""


class FollowUpBackend(ABC):
    @abstractmethod
    def start_ask(self, investigation_id: str, question: str) -> dict:
        """Start asking a follow-up question. Returns {job_id, status}."""

    @abstractmethod
    def get_ask_status(self, investigation_id: str, job_id: str) -> dict | None:
        """Poll a question's job. Returns None if the backend has nothing
        for this job_id yet."""

    @abstractmethod
    def get_conversation(self, investigation_id: str) -> dict:
        """Returns the existing conversation for this investigation, or
        {"conversation": []} if none exists yet."""


class UnavailableFollowUpBackend(FollowUpBackend):
    """Local/S3 data sources have no live endpoint to ask a question through."""

    _MESSAGE = "Follow-up questions require a REST backend. Configure one on the Settings page."

    def start_ask(self, investigation_id: str, question: str) -> dict:
        raise FollowUpActionError(self._MESSAGE)

    def get_ask_status(self, investigation_id: str, job_id: str) -> dict | None:
        return None

    def get_conversation(self, investigation_id: str) -> dict:
        # Reading conversation history is harmless to no-op when there's
        # no live backend - an empty conversation is the honest answer,
        # not an error, since local/S3 mode never had one to begin with.
        return {"investigation_id": investigation_id, "conversation": []}


class RestFollowUpBackend(FollowUpBackend, RestBackendBase):
    """Calls the real backend endpoints."""

    def start_ask(self, investigation_id: str, question: str) -> dict:
        import requests

        url = f"{self._base_url}/investigation/{investigation_id}/follow-up"
        try:
            # Starting the job is now just a thread spawn server-side, not
            # the Gemini call itself - a short timeout is enough.
            response = requests.post(url, json={"question": question}, headers=self._headers(), timeout=15)
            if response.status_code >= 400:
                detail = response.json().get("detail") if response.headers.get("content-type", "").startswith("application/json") else response.text
                raise FollowUpActionError(str(detail) if detail else f"Follow-up request failed ({response.status_code}).")
            return response.json()
        except FollowUpActionError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface as FollowUpActionError to callers
            raise FollowUpActionError(f"Failed to POST {url}: {exc}") from exc

    def get_ask_status(self, investigation_id: str, job_id: str) -> dict | None:
        import requests

        url = f"{self._base_url}/investigation/{investigation_id}/follow-up/jobs/{job_id}"
        try:
            response = requests.get(url, headers=self._headers(), timeout=10)
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json()
        except Exception as exc:  # noqa: BLE001
            raise FollowUpActionError(f"Failed to GET {url}: {exc}") from exc

    def get_conversation(self, investigation_id: str) -> dict:
        import requests

        url = f"{self._base_url}/investigation/{investigation_id}/follow-up"
        try:
            response = requests.get(url, headers=self._headers(), timeout=15)
            if response.status_code == 404:
                return {"investigation_id": investigation_id, "conversation": []}
            response.raise_for_status()
            return response.json()
        except Exception as exc:  # noqa: BLE001
            raise FollowUpActionError(f"Failed to GET {url}: {exc}") from exc


def get_follow_up_backend(config: AppConfig) -> FollowUpBackend:
    """Factory: mirrors get_investigation_backend()/get_cost_explorer_backend()/
    get_resource_discovery_backend() - the single switch point."""
    if config.data_source_type == "rest" and config.rest_base_url:
        return RestFollowUpBackend(base_url=config.rest_base_url, api_key=config.rest_api_key)
    return UnavailableFollowUpBackend()


class FollowUpService:
    def __init__(self, backend: FollowUpBackend):
        self._backend = backend

    @property
    def is_live(self) -> bool:
        return isinstance(self._backend, RestFollowUpBackend)

    def start_ask(self, investigation_id: str, question: str) -> dict:
        return self._backend.start_ask(investigation_id, question)

    def get_ask_status(self, investigation_id: str, job_id: str) -> dict | None:
        return self._backend.get_ask_status(investigation_id, job_id)

    def get_conversation(self, investigation_id: str) -> dict:
        return self._backend.get_conversation(investigation_id)
