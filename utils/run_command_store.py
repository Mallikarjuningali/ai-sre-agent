"""
=========================================================
AI SRE AGENT
Module : Run Command Store
Purpose:
    Append-only audit trail for the free-form Run Command admin tool
    (api/run_command_manager.py) - output/run_command_audit.json, a
    single flat growing list. Unlike utils/remediation_store.py this
    feature has no investigation_id to key a per-file history on: every
    call, from every instance, lands in this one file, newest last.
    Same atomic-write-then-replace technique as remediation_store.py so
    a reader never observes a half-written file.
=========================================================
"""

import json
import os
import threading
from datetime import datetime, UTC
from pathlib import Path
from typing import Any, Dict, List, Optional

AUDIT_PATH = Path("output/run_command_audit.json")

_lock = threading.Lock()


def _atomic_write(records: List[Dict[str, Any]]) -> None:
    AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = AUDIT_PATH.with_suffix(AUDIT_PATH.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(records, f, indent=2, default=str)
    os.replace(tmp_path, AUDIT_PATH)


def list_records() -> List[Dict[str, Any]]:
    """[] when nothing has ever been run - a valid, honest state, not an
    error. A corrupt/unreadable file is also treated as empty rather
    than raised, since this is an audit trail, not a source of truth
    anything else depends on."""
    if not AUDIT_PATH.exists():
        return []
    try:
        with open(AUDIT_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return []


def append_record(
    instance_id: str,
    command: str,
    status: str,
    result: Optional[Dict[str, Any]] = None,
    error: Optional[str] = None,
) -> Dict[str, Any]:
    record = {
        "instance_id": instance_id,
        "command": command,
        "status": status,
        "result": result,
        "error": error,
        "ran_at": datetime.now(UTC).isoformat(),
    }
    with _lock:
        records = list_records()
        records.append(record)
        _atomic_write(records)
    return record
