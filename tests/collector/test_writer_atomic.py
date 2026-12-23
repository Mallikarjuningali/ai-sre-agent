"""
Tests for utils/writer.py::write_json() (issue #9, part 4).

Before this fix, write_json() did `open(filepath, "w")` directly -
which truncates the destination file immediately, before a single byte
of the new content has been written. A crash or kill mid-write (or
mid-json.dump) left a truncated/corrupt file on disk; context_builder.
py's load_json() would catch the resulting JSONDecodeError and
silently return {}, blanking that collector's section of the dashboard
with no indication anything had gone wrong.

Fix: write to a temp file in the same directory, then atomically
os.replace() it into place - a reader only ever sees the old complete
file or the new complete file, never a partial one.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.cost_explorer import _helpers as h  # noqa: F401 - sys.path + datetime.UTC shim

import utils.writer as writer_mod


class TestWriteJsonAtomic(unittest.TestCase):

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_output_dir = writer_mod.OUTPUT_DIR
        writer_mod.OUTPUT_DIR = self._tmpdir.name

    def tearDown(self):
        writer_mod.OUTPUT_DIR = self._orig_output_dir
        self._tmpdir.cleanup()

    def test_writes_correct_content_and_no_leftover_temp_files(self):
        writer_mod.write_json("alb.json", {"collector": "alb", "resources": [1, 2, 3]})

        filepath = Path(self._tmpdir.name) / "alb.json"
        self.assertTrue(filepath.exists())
        self.assertEqual(json.loads(filepath.read_text()), {"collector": "alb", "resources": [1, 2, 3]})

        leftovers = [p for p in Path(self._tmpdir.name).iterdir() if p.name != "alb.json"]
        self.assertEqual(leftovers, [])

    def test_existing_file_untouched_and_temp_file_removed_on_write_failure(self):
        filepath = Path(self._tmpdir.name) / "alb.json"
        filepath.write_text(json.dumps({"collector": "alb", "resources": ["old"]}))

        with patch.object(json, "dump", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                writer_mod.write_json("alb.json", {"collector": "alb", "resources": ["new"]})

        # The pre-existing file must survive a failed write untouched -
        # os.replace() never ran, since json.dump() raised before it.
        self.assertEqual(json.loads(filepath.read_text()), {"collector": "alb", "resources": ["old"]})

        # No orphaned .tmp file left behind in the output directory.
        leftovers = [p for p in Path(self._tmpdir.name).iterdir() if p.name != "alb.json"]
        self.assertEqual(leftovers, [])

    def test_temp_file_created_in_same_directory_as_target(self):
        """os.replace() is only atomic when source and destination share a
        filesystem - this is what guarantees that, regardless of OUTPUT_DIR's
        location (e.g. a different mount than the system temp dir)."""
        seen_dirs = []
        orig_mkstemp = tempfile.mkstemp

        def spy_mkstemp(*args, **kwargs):
            seen_dirs.append(kwargs.get("dir"))
            return orig_mkstemp(*args, **kwargs)

        with patch.object(tempfile, "mkstemp", side_effect=spy_mkstemp):
            writer_mod.write_json("autoscaling.json", {"collector": "autoscaling"})

        self.assertEqual(seen_dirs, [self._tmpdir.name])


if __name__ == "__main__":
    unittest.main()
