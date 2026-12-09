# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise DEFLATE validation without requiring DPU hardware."""

import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zlib

SCRIPT = Path(__file__).resolve().parents[1] / "bin/bluefield_doca_deflate.py"
SPEC = importlib.util.spec_from_file_location("bluefield_doca_deflate", SCRIPT)
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


class DeflateTests(unittest.TestCase):
    def test_bad_pci_is_rejected_before_running_commands(self):
        for address in ("", "03:00.0", "0000:03:00.8", "0000:03:00.0;id"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                helper.check(address)

    def check_fixture(self, *, restored=None, output=None):
        calls = []

        def run(args, *, cwd, timeout):
            calls.append(args)
            if args[0] == "pkg-config":
                return subprocess.CompletedProcess(
                    args, 0, "-ldoca_compress", ""
                )
            if args[0] == "cc":
                return subprocess.CompletedProcess(args, 0, "", "")
            self.assertEqual(args[args.index("-p") + 1], "0000:03:00.0")
            self.assertIn("--with-frame", args)
            source = Path(args[args.index("-f") + 1])
            self.assertEqual(
                zlib.decompress(source.read_bytes()), helper.PAYLOAD
            )
            target = Path(args[args.index("-o") + 1])
            target.write_bytes(
                restored if restored is not None else helper.PAYLOAD
            )
            return subprocess.CompletedProcess(
                args,
                0,
                (
                    output
                    if output is not None
                    else "Sample finished successfully"
                ),
                "",
            )

        with tempfile.TemporaryDirectory() as sample:
            with patch.object(helper, "command", side_effect=run):
                helper.check("0000:03:00.0", Path(sample))
        return calls

    def test_decompresses_fixture_and_compares_output(self):
        calls = self.check_fixture()
        self.assertEqual(
            [Path(c[0]).name for c in calls],
            ["pkg-config", "cc", "decompress"],
        )

    def test_mismatch_or_missing_success_does_not_pass(self):
        for kwargs in ({"restored": b"wrong"}, {"output": "task completed"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.check_fixture(**kwargs)

    def test_command_failure_and_timeout_do_not_pass(self):
        with patch.object(
            helper.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 1, "", "error"),
        ):
            with self.assertRaises(ValueError):
                helper.command(["cc"], cwd="/", timeout=120)
        with patch.object(
            helper.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("cc", 120),
        ):
            with self.assertRaises(subprocess.TimeoutExpired):
                helper.command(["cc"], cwd="/", timeout=120)


if __name__ == "__main__":
    unittest.main()
