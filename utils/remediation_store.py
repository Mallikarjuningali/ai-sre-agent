"""
=========================================================
AI SRE AGENT
Module : Remediation Store
Purpose:
    Persist the optional Remediation actions feature's full audit trail,
    one JSON file per investigation - output/remediations/<investigation_id>.json.
    Adapted from utils/log_investigation_store.py's exact atomic-write /
    per-id-lock mechanism, but holds a GROWING, APPEND-ONLY list of
    proposal records per investigation_id, never a single overwritten
    latest result - every propose/approve/reject/execute step for this
    investigation must remain visible afterward, since this is the audit
    trail for the one feature in this codebase that can mutate real
    production state.

    investigation_id is the same opaque f"{run_id}__{resource_id}" string
    used by Log Investigation/Follow-Up Q&A - this module treats it as
    nothing more than a filename stem, exactly like those modules do.

    Concurrency: one threading.Lock per investigation_id, created lazily -
    identical mechanism to log_investigation_store.py's _lock_for(), so
    two concurrent remediation actions for the SAME investigation can't
    interleave their writes and corrupt the history.
=========================================================
"""

import json
import os
import threading
from datetime import datetime, UTC
from pathlib import Path
from typing import Any, Dict, List, Optional

from utils.path_safety import validate_file_id

REMEDIATIONS_DIR = Path("output/remediations")

_locks_guard = threading.Lock()
_locks: Dict[str, threading.Lock] = {}


def _lock_for(investigation_id: str) -> threading.Lock:
    with _locks_guard:
        lock = _locks.get(investigation_id)
        if lock is None:
            lock = threading.Lock()
            _locks[investigation_id] = lock
        return lock


def _path_for(investigation_id: str) -> Path:
    # Defense in depth - see utils/conversation_store.py::_path_for.
    REMEDIATIONS_DIR.mkdir(parents=True, exist_ok=True)
    return REMEDIATIONS_DIR / f"{validate_file_id(investigation_id, 'investigation_id')}.json"


def _atomic_write(path: Path, data: dict) -> None:
    """Write-to-temp + os.replace() - same technique as
    utils/log_investigation_store.py, so a reader never observes a
    half-written file."""
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)
    os.replace(tmp_path, path)


def load_history(investigation_id: str) -> Optional[Dict[str, Any]]:
    """None when this investigation has never had a remediation
    proposal - a valid, honest "nothing proposed yet" state, not an
    error. A structurally invalid investigation_id (rejected by
    validate_file_id) also yields None."""
    try:
        path = _path_for(investigation_id)
    except ValueError:
        return None
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


def list_proposals(investigation_id: str) -> List[Dict[str, Any]]:
    history = load_history(investigation_id)
    return history["proposals"] if history else []


def get_proposal(investigation_id: str, proposal_id: str) -> Optional[Dict[str, Any]]:
    for proposal in list_proposals(investigation_id):
        if proposal["proposal_id"] == proposal_id:
            return proposal
    return None


def append_proposal(
    investigation_id: str,
    proposal_id: str,
    run_id: str,
    resource_id: str,
    resource_type: Optional[str],
    action: Optional[str],
    params: Dict[str, Any],
    reason: str,
) -> Dict[str, Any]:
    """Appends a new "proposed" record - never overwrites or removes any
    prior record for this investigation_id. Returns the new record."""

    record = {
        "proposal_id": proposal_id,
        "run_id": run_id,
        "resource_id": resource_id,
        "resource_type": resource_type,
        "action": action,
        "params": params,
        "reason": reason,
        "status": "proposed",
        "proposed_at": datetime.now(UTC).isoformat(),
        "decided_at": None,
        "execution_result": None,
    }

    with _lock_for(investigation_id):
        history = load_history(investigation_id) or {
            "investigation_id": investigation_id,
            "proposals": [],
        }
        history["proposals"].append(record)
        _atomic_write(_path_for(investigation_id), history)
        return record


def update_proposal(
    investigation_id: str,
    proposal_id: str,
    status: str,
    execution_result: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Updates the given proposal_id's status in place (e.g. "approved",
    "rejected", "executed", "execution_failed") - the record itself
    (action/params/reason/proposed_at) is never altered, only its
    status/decided_at/execution_result. Returns the updated record, or
    None if proposal_id doesn't exist for this investigation_id - the
    caller must treat that as "nothing to update", never fabricate one."""

    with _lock_for(investigation_id):
        history = load_history(investigation_id)
        if not history:
            return None

        updated = None
        for proposal in history["proposals"]:
            if proposal["proposal_id"] == proposal_id:
                proposal["status"] = status
                proposal["decided_at"] = datetime.now(UTC).isoformat()
                if execution_result is not None:
                    proposal["execution_result"] = execution_result
                updated = proposal
                break

        if updated is None:
            return None

        _atomic_write(_path_for(investigation_id), history)
        return updated
