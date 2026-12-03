# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the UDP job without running the real network helper."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


class Iperf3UdpJobTests(unittest.TestCase):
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
            / "units/network/iperf3-udp.yaml"
        )
        self.jobs = {
            job["id"]: job for job in yaml.safe_load_all(source.read_text())
        }
        self.env = dict(
            os.environ,
            PLAINBOX_PROVIDER_UNITS=str(units),
            TEST_INTERFACE_IPERF="p0",
            TEST_TARGET_IPERF="192.0.2.20",
            IPERF_RUNTIME="10",
            IPERF_UDP_BANDWIDTH_MBPS="100.5",
            IPERF_UDP_MAX_LOSS_PERCENT="0",
        )

    def invoke(self, direction, **overrides):
        job = self.jobs[f"bluefield/network/iperf3-udp-{direction}"]
        return subprocess.run(
            ["sh", "-c", job["command"]],
            env=dict(self.env, **overrides),
            capture_output=True,
            text=True,
            timeout=5,
        )

    def test_udp_jobs_pass_limits_and_no_toggle_flag(self):
        expected = [
            "test",
            "-i",
            "p0",
            "-t",
            "iperf",
            "-3",
            "--target",
            "192.0.2.20",
            "--runtime",
            "10",
            "--udp",
            "--udp-bandwidth-mbps",
            "100.5",
            "--maximum-loss-percent",
            "0",
            "--num-threads",
            "1",
            "--dont-toggle-ifaces",
        ]
        for direction in ("forward", "reverse"):
            with self.subTest(direction=direction):
                result = self.invoke(direction)
                self.assertEqual(result.returncode, 30, result.stderr)
                flags = ["--reverse"] if direction == "reverse" else []
                self.assertEqual(result.stdout.splitlines(), expected + flags)

    def test_missing_input_fails_before_the_helper_runs(self):
        for direction in ("forward", "reverse"):
            for name in self.jobs[f"bluefield/network/iperf3-udp-{direction}"][
                "environ"
            ]:
                if name == "BLUEFIELD_IPERF_OFFLOAD_CONFIG":
                    continue  # Offload evidence is opt-in.
                with self.subTest(direction=direction, name=name):
                    result = self.invoke(direction, **{name: ""})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")

    def test_missing_base_helper_fails_explicitly(self):
        self.helper.unlink()
        for direction in ("forward", "reverse"):
            with self.subTest(direction=direction):
                result = self.invoke(direction)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("same Checkbox source checkout", result.stderr)
