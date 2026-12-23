"""
Shared base for the per-feature RestXBackend classes (issue #14).

cost_explorer_service.py, execution_service.py, follow_up_service.py,
investigation_service.py, log_investigation_service.py and
resource_discovery_service.py each independently defined their own
RestXBackend.__init__ (store base_url/api_key) and _headers() (build
the Accept/Content-Type/Bearer headers) - byte-identical in 5 of the 6,
and already drifted in the 6th (resource_discovery_service.py's
_headers() omits Content-Type, since it only ever GETs with no body).
Each RestXBackend's actual HTTP call (method, path, request/response
shape, exception type) still lives in its own service module - only
this shared plumbing moves here.
"""
from __future__ import annotations


class RestBackendBase:
    def __init__(self, base_url: str, api_key: str | None = None):
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key

    def _headers(self, include_content_type: bool = True) -> dict:
        headers = {"Accept": "application/json"}
        if include_content_type:
            headers["Content-Type"] = "application/json"
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers
