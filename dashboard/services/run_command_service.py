"""
RunCommandService (dashboard client) — the separate, human-only admin
tool: run ANY shell command on a chosen EC2 instance via AWS Systems
Manager Run Command. No Gemini involvement, no fixed action menu,
unlike dashboard/services/remediation_service.py — this is the only
service in this codebase whose backend call executes genuinely
free-form, human-typed text on real AWS infrastructure. The dashboard's
own confirmation dialog (components/views/run_command.py) is the only
thing standing between typing a command and it running.

Contract:

    POST /instances/{instance_id}/run-command
      request:  { "command": "..." }
      response: { "status": "Success|Failed|Cancelled|TimedOut",
                  "stdout": "...", "stderr": "...", "exit_code": int }

    GET /run-command/history
      response: { "records": [ {"instance_id", "command", "status",
                                 "result", "error", "ran_at"}, ... ] }
      The full append-only audit trail, across all instances.
"""
from __future__ import annotations

from abc import ABC, abstractmethod

from .config import AppConfig
from .rest_backend import RestBackendBase


class RunCommandActionError(Exception):
    """Raised when a run-command request cannot reach a backend, or the
    backend rejects it (unknown instance, blank command, AWS-level
    failure) - the HTTP status/detail is folded into the message so the
    UI can show it directly."""


class RunCommandBackend(ABC):
    @abstractmethod
    def run_command(self, instance_id: str, command: str) -> dict:
        """Runs command on instance_id. Returns
        {"status", "stdout", "stderr", "exit_code"}."""

    @abstractmethod
    def get_history(self) -> list:
        """Returns the full append-only audit trail (all instances)."""


class UnavailableRunCommandBackend(RunCommandBackend):
    """Local/S3 data sources have no live endpoint to run a command
    through."""

    _MESSAGE = "Run Command requires a REST backend. Configure one on the Settings page."

    def run_command(self, instance_id: str, command: str) -> dict:
        raise RunCommandActionError(self._MESSAGE)

    def get_history(self) -> list:
        return []


class RestRunCommandBackend(RunCommandBackend, RestBackendBase):
    """Calls the real backend endpoints."""

    def run_command(self, instance_id: str, command: str) -> dict:
        import requests

        url = f"{self._base_url}/instances/{instance_id}/run-command"
        try:
            response = requests.post(url, headers=self._headers(), json={"command": command}, timeout=45)
            if response.status_code >= 400:
                detail = response.json().get("detail") if response.headers.get("content-type", "").startswith("application/json") else response.text
                raise RunCommandActionError(str(detail) if detail else f"Run command request failed ({response.status_code}).")
            return response.json()
        except RunCommandActionError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface as RunCommandActionError to callers
            raise RunCommandActionError(f"Failed to POST {url}: {exc}") from exc

    def get_history(self) -> list:
        import requests

        url = f"{self._base_url}/run-command/history"
        try:
            response = requests.get(url, headers=self._headers(), timeout=15)
            response.raise_for_status()
            return response.json().get("records") or []
        except Exception as exc:  # noqa: BLE001
            raise RunCommandActionError(f"Failed to GET {url}: {exc}") from exc


def get_run_command_backend(config: AppConfig) -> RunCommandBackend:
    """Factory: mirrors get_remediation_backend()/get_log_investigation_backend()
    - the single switch point."""
    if config.data_source_type == "rest" and config.rest_base_url:
        return RestRunCommandBackend(base_url=config.rest_base_url, api_key=config.rest_api_key)
    return UnavailableRunCommandBackend()


class RunCommandService:
    def __init__(self, backend: RunCommandBackend):
        self._backend = backend

    @property
    def is_live(self) -> bool:
        return isinstance(self._backend, RestRunCommandBackend)

    def run_command(self, instance_id: str, command: str) -> dict:
        return self._backend.run_command(instance_id, command)

    def get_history(self) -> list:
        return self._backend.get_history()
