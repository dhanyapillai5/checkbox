# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Validate OVS full-MTU probe gating without sending packets."""

from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_ovs_mtu as mtu


class OvsMtuTests(unittest.TestCase):
    def setUp(self):
        self.state = {
            "status": "ready",
            "restored": False,
            "boot_id": "boot",
            "config": {"bridge": "bf-test", "management_peer_ip": "192.0.2.1"},
            "network": {"addresses": []},
            "endpoint": {
                "status": "ready",
                "restored": False,
                "ifindex": 8,
                "config": {
                    "address": "198.51.100.1/30",
                    "peer_ip": "198.51.100.2",
                    "mtu": 9000,
                },
            },
        }
        self.link = {"ifindex": 8, "mtu": 9000, "flags": ["UP"]}
        self.addresses = [
            {"family": "inet", "local": "198.51.100.1", "prefixlen": 30}
        ]
        self.enterContext(
            patch.object(
                mtu.endpoint,
                "observe",
                return_value=(self.link, self.addresses),
            )
        )
        self.query = Mock(
            return_value=[
                {
                    "dst": "198.51.100.2",
                    "dev": "bf-test",
                    "prefsrc": "198.51.100.1",
                }
            ]
        )
        self.execute = Mock(
            return_value=subprocess.CompletedProcess(
                [], 0, "5 packets transmitted, 5 received, 0% packet loss", ""
            )
        )

    def probe(self):
        return mtu.probe(self.state, query=self.query, execute=self.execute)

    def test_requires_full_mtu_df_interface_and_retains_evidence(self):
        result = self.probe()
        self.assertEqual(result["payload_bytes"], 8972)
        self.assertEqual(result["received"], 5)
        args = self.execute.call_args.args[0]
        self.assertEqual(args[args.index("-I") + 1], "bf-test")
        self.assertEqual(args[args.index("-M") + 1], "do")
        self.assertEqual(args[args.index("-s") + 1], "8972")
        self.assertEqual(self.execute.call_args.kwargs["timeout"], 20)

    def test_restored_or_unready_state_prevents_traffic(self):
        for obj, key, value in (
            (self.state, "status", "restored"),
            (self.state["endpoint"], "restored", True),
        ):
            original = obj[key]
            obj[key] = value
            with self.assertRaisesRegex(ValueError, "ready"):
                self.probe()
            obj[key] = original
        self.execute.assert_not_called()

    def test_wrong_interface_address_mtu_or_route_prevents_traffic(self):
        for key, value in (("ifindex", 99), ("mtu", 1500), ("flags", [])):
            original = self.link[key]
            self.link[key] = value
            with self.assertRaises(ValueError):
                self.probe()
            self.link[key] = original
        self.addresses[0]["local"] = "198.51.100.2"
        with self.assertRaises(ValueError):
            self.probe()
        self.addresses[0]["local"] = "198.51.100.1"
        self.query.return_value[0]["gateway"] = "198.51.100.3"
        with self.assertRaisesRegex(ValueError, "direct OVS"):
            self.probe()
        self.execute.assert_not_called()

    def test_partial_ambiguous_failed_and_timed_out_probes_fail(self):
        good = self.execute.return_value.stdout
        for code, output in (
            (1, good),
            (0, good + "\n" + good),
            (0, "5 packets transmitted, 4 received, 20% packet loss"),
            (0, "reply received"),
        ):
            self.execute.return_value = subprocess.CompletedProcess(
                [], code, output, ""
            )
            with self.assertRaises(ValueError):
                self.probe()
        self.execute.side_effect = subprocess.TimeoutExpired("ping", 20)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.probe()


if __name__ == "__main__":
    unittest.main()
