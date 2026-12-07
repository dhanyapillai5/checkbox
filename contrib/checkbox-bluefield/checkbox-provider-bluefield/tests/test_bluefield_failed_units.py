# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only
"""Check failed-unit detection and query-failure handling."""

import contextlib
import importlib.util
import io
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "bin/bluefield_failed_units.py"
SPEC = importlib.util.spec_from_file_location("bluefield_failed_units", SCRIPT)
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


def done(code=0, out="", err=""):
    return subprocess.CompletedProcess([], code, out, err)


class FailedUnitTests(unittest.TestCase):
    def run_main(self, *results):
        output = io.StringIO()
        with patch.object(
            helper.subprocess, "run", side_effect=list(results)
        ) as run, contextlib.redirect_stdout(
            output
        ), contextlib.redirect_stderr(
            output
        ):
            code = helper.main()
        return code, run, output.getvalue()

    def test_no_failed_units_passes_without_journal_queries(self):
        code, run, _ = self.run_main(done())
        self.assertEqual(code, 0)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], helper.LIST)
        self.assertEqual(run.call_args.kwargs["timeout"], 30)

    def test_failed_units_fail_and_show_each_journal(self):
        listing = (
            "a.service loaded failed failed A\n"
            "b.mount loaded failed failed B\n"
        )
        code, run, output = self.run_main(
            done(out=listing), done(out="log a"), done(out="log b")
        )
        self.assertEqual(code, 1)
        self.assertIn("a.service b.mount", output)
        self.assertIn("log a", output)
        self.assertEqual(
            run.call_args_list[2].args[0][:4],
            ["journalctl", "-b", "-u", "b.mount"],
        )

    def test_unavailable_journal_does_not_hide_failure(self):
        code, _, output = self.run_main(
            done(out="a.service loaded failed failed A\n"),
            subprocess.TimeoutExpired("journalctl", 30),
        )
        self.assertEqual(code, 1)
        self.assertIn("Journal unavailable", output)

    def test_query_failure_or_timeout_fails(self):
        for result in (
            done(1, err="denied"),
            subprocess.TimeoutExpired("systemctl", 30),
            FileNotFoundError("systemctl"),
        ):
            with self.subTest(result=result):
                self.assertEqual(self.run_main(result)[0], 1)


if __name__ == "__main__":
    unittest.main()
