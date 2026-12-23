"""
=========================================================
AI SRE AGENT
Module : JSON Writer
Author : Mallikarjun
Purpose:
    Write collector output to JSON files.
=========================================================
"""

# =========================================================
# Import Required Libraries
# =========================================================

import json
import os
import tempfile
from pathlib import Path

# =========================================================
# Create Output Directory
# =========================================================

OUTPUT_DIR = "output/raw"

os.makedirs(OUTPUT_DIR, exist_ok=True)

# =========================================================
# Write JSON File
# =========================================================

def write_json(filename, data):
    """
    Write data to JSON file.

    Atomic (issue #9): writes to a temp file in the same directory first,
    then atomically renames it into place via os.replace(). A plain
    open(filepath, "w") truncates the existing file immediately, so a
    crash or kill mid-write (or mid-json.dump) left a truncated/corrupt
    file on disk; context_builder.py's load_json() would catch the
    resulting JSONDecodeError and silently return {}, blanking that
    collector's section of the dashboard with no indication anything
    went wrong. os.replace() is atomic on POSIX as long as the temp file
    is on the same filesystem, which creating it inside OUTPUT_DIR itself
    guarantees - readers either see the old complete file or the new
    complete file, never a partial one.
    """

    filepath = os.path.join(
        OUTPUT_DIR,
        filename
    )

    fd, tmp_path = tempfile.mkstemp(
        dir=OUTPUT_DIR,
        prefix=f".{filename}.",
        suffix=".tmp",
    )

    try:

        with os.fdopen(fd, "w") as file:

            json.dump(
                data,
                file,
                indent=4,
                default=str
            )

        os.replace(tmp_path, filepath)

    except Exception:

        try:
            os.remove(tmp_path)
        except OSError:
            pass

        raise

    print(f"\nJSON written to {filepath}")


# =========================================================
# Atomic Write For An Arbitrary Path (dashboard feed JSON)
# =========================================================

def atomic_write_json(path: Path, obj) -> None:
    """Write-to-temp + os.replace() so a dashboard poller never observes
    a half-written file (a mid-write JSONDecodeError on one feed file
    alone is enough to blank a whole section of the dashboard).

    Same technique as write_json() above, but for an arbitrary absolute
    Path rather than a filename under this module's fixed OUTPUT_DIR -
    used by utils/dashboard_export.py and utils/cost_dashboard_export.py
    for their dashboard-feed JSON (issue #14: these two modules each
    carried their own byte-identical private copy of this function;
    cost_dashboard_export.py's even said so in its own docstring)."""

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp_path, path)
