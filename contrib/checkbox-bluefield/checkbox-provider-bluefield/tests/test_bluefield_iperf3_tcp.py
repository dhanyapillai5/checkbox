# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the TCP job commands without running the real helper."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


class Iperf3TcpJobsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        checkout = Path(temporary.name)
        units = checkout / (
            "contrib/checkbox-bluefield/checkbox-provider-bluefield/units"
        )
        units.mkdir(parents=True)
        self.helper = checkout / "providers/base/bin/network.py"
        self.helper.parent.mkdir(parents=True)
        self.helper.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\nexit 30\n')
        self.helper.chmod(0o755)
        source = (
            Path(__file__).resolve().parents[1]
            / "units/network/iperf3-tcp.yaml"
        )
        self.jobs = list(yaml.safe_load_all(source.read_text()))
        self.env = dict(
            os.environ,
            PLAINBOX_PROVIDER_UNITS=str(units),
            TEST_INTERFACE_IPERF="p0",
            TEST_TARGET_IPERF="192.0.2.20",
            IPERF_RUNTIME="10",
            IPERF_TCP_FAIL_THRESHOLD="80",
        )

    def invoke(self, job):
        return subprocess.run(
            ["sh", "-c", job["command"]],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=5,
        )

    def test_both_directions_preserve_other_interfaces(self):
        for job in self.jobs:
            with self.subTest(job=job["id"]):
                result = self.invoke(job)
                self.assertEqual(result.returncode, 30, result.stderr)
                args = result.stdout.splitlines()
                self.assertIn("--dont-toggle-ifaces", args)
                self.assertEqual(
                    "--reverse" in args, job["id"].endswith("-reverse")
                )

    def test_missing_base_helper_fails_explicitly(self):
        self.helper.unlink()
        result = self.invoke(self.jobs[0])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("same Checkbox source checkout", result.stderr)
