"""Bind offload capture to the existing performance command and direction."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import bluefield_iperf_offload as job

CONFIG = {
    "client_ip": "192.0.2.1",
    "forward": {"ingress": "pf0hpf", "egress": "p0"},
    "reverse": {"ingress": "p0", "egress": "pf0hpf"},
    "client_ports": {
        "tcp-forward": 42001,
        "tcp-reverse": 42002,
        "udp-forward": 42003,
        "udp-reverse": 42004,
    },
}


class IperfOffloadTests(unittest.TestCase):
    def test_reverse_uses_server_as_source_and_selected_client_data_port(self):
        self.assertEqual(
            job.flow_for(CONFIG, "udp-reverse", "192.0.2.2"),
            {
                "protocol": "udp",
                "src": "192.0.2.2",
                "dst": "192.0.2.1",
                "src_port": 5201,
                "dst_port": 42004,
                **CONFIG["reverse"],
            },
        )

    def test_does_not_reuse_client_port_across_jobs(self):
        ports = CONFIG["client_ports"] | {"tcp-forward": 42002}
        with self.assertRaisesRegex(ValueError, "distinct"):
            job.flow_for(
                CONFIG | {"client_ports": ports}, "tcp-forward", "192.0.2.2"
            )

    def test_default_invokes_unmodified_helper(self):
        with (
            patch.object(
                sys, "argv", ["job", "tcp-forward", "--", "/helper", "test"]
            ),
            patch.dict(os.environ, {}, clear=True),
            patch.object(job.os, "execv", side_effect=SystemExit) as execute,
            self.assertRaises(SystemExit),
        ):
            job.main()
        execute.assert_called_once_with("/helper", ["/helper", "test"])

    def test_offload_miss_is_reported_separately_from_traffic_status(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(CONFIG))
            args = ["job", "tcp-forward", "--", "/helper", "test"]
            env = {
                "BLUEFIELD_IPERF_OFFLOAD_CONFIG": str(path),
                "TEST_TARGET_IPERF": "192.0.2.2",
                "IPERF_RUNTIME": "30",
            }
            with (
                patch.object(sys, "argv", args),
                patch.dict(os.environ, env),
                patch.object(job.signal, "signal"),
                patch.object(
                    job, "capture", return_value={"status": "failed"}
                ) as capture,
                patch("builtins.print") as output,
            ):
                self.assertEqual(job.main(), 0)
                capture.assert_called_once_with(
                    ["/helper", "test", "--client-port", "42001"],
                    job.flow_for(CONFIG, "tcp-forward", "192.0.2.2"),
                    55,
                    report_only=True,
                )
                self.assertIn('"status": "failed"', output.call_args.args[0])
                capture.side_effect = subprocess.CalledProcessError(
                    30, "traffic"
                )
                self.assertEqual(job.main(), 30)
