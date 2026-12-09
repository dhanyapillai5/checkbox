# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Behavioural tests for the absent-files assertion."""

import contextlib
import importlib.util
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "bin/dpu_absent_files.py"
SPEC = importlib.util.spec_from_file_location("dpu_absent_files", SCRIPT)
files = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(files)


class AbsentFilesTests(unittest.TestCase):
    def run_check(self, environment):
        output = io.StringIO()
        with patch.dict(os.environ, environment, clear=True):
            with contextlib.redirect_stdout(output):
                with contextlib.redirect_stderr(output):
                    status = files.main()
        return status, output.getvalue()

    def test_absent_files_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = [str(Path(directory) / name) for name in ("one", "two")]
            status, output = self.run_check(
                {"DPU_ABSENT_FILES": " ".join(paths)}
            )
            self.assertEqual(status, 0)
            for path in paths:
                self.assertIn("PASS: absent " + path, output)

    def test_files_directories_and_dangling_symlinks_are_present(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "file").touch()
            (root / "directory").mkdir()
            (root / "symlink").symlink_to(root / "missing")
            for name in ("file", "directory", "symlink"):
                with self.subTest(name=name):
                    path = str(root / name)
                    status, output = self.run_check(
                        {"DPU_ABSENT_FILES": path}
                    )
                    self.assertEqual(status, 1)
                    self.assertIn("FAIL: present " + path, output)

    def test_invalid_absence_inputs_fail_before_observation(self):
        for value in ("", " ", "relative", "/", "/a /a", "/a/../b", "/a/./b"):
            with self.subTest(value=value), patch.object(
                Path, "lstat"
            ) as stat:
                status, _ = self.run_check(
                    {"DPU_ABSENT_FILES": value}
                )
                self.assertEqual(status, 2)
                stat.assert_not_called()

    def test_permission_and_invalid_parent_errors_are_not_absence(self):
        for error in (PermissionError("denied"), NotADirectoryError("parent")):
            with self.subTest(error=error), patch.object(
                Path, "lstat", side_effect=error
            ):
                status, output = self.run_check(
                    {"DPU_ABSENT_FILES": "/some/file"}
                )
                self.assertEqual(status, 2)
                self.assertIn("FAIL:", output)


if __name__ == "__main__":
    unittest.main()
