# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only
"""Verify path and packet-loss decisions without sending traffic."""

import copy
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_network_mtu as mtu


class MtuTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "address": "198.51.100.1/30",
            "mtu": 9000,
            "bond_interface": "bf-bond",
            "vlan_interface": "bf-vlan",
            "members": [{"name": "p0"}, {"name": "p1"}],
        }
        self.state = {
            "config": self.config,
            "status": "ready",
            "restored": False,
            "boot_id": "boot",
        }
        self.identity = self.enterContext(
            patch.object(mtu.runtime, "identity", return_value=self.config)
        )
        self.links = {
            name: {"mtu": 9000, "flags": ["UP"]}
            for name in ("bf-bond", "bf-vlan", "p0", "p1")
        }
        for name in ("p0", "p1"):
            self.links[name]["master"] = "bf-bond"
        self.enterContext(
            patch.object(mtu.runtime, "owned_links", return_value=self.links)
        )
        self.route = [
            {
                "dst": "198.51.100.2",
                "dev": "bf-vlan",
                "prefsrc": "198.51.100.1",
            }
        ]
        self.query = Mock(return_value=self.route)
        self.execute = Mock(
            return_value=subprocess.CompletedProcess(
                [],
                0,
                "5 packets transmitted, 5 received, 0% packet loss\n",
                "",
            )
        )

    def probe(self, target="198.51.100.2"):
        return mtu.probe(self.state, target, self.query, self.execute)

    def test_full_mtu_no_fragmentation_and_exact_route(self):
        result = self.probe()
        self.assertEqual(result["payload_bytes"], 8972)
        args = self.execute.call_args.args[0]
        self.assertEqual(args[args.index("-M") + 1], "do")
        self.assertEqual(args[args.index("-I") + 1], "bf-vlan")
        self.assertEqual(args[args.index("-s") + 1], "8972")
        self.assertEqual(self.execute.call_args.kwargs["timeout"], 20)

    def test_wrong_route_cannot_send_packets(self):
        original = copy.deepcopy(self.route[0])
        for change in (
            {"dev": "oob_net0"},
            {"gateway": "198.51.100.3"},
            {"prefsrc": "10.241.0.1"},
            {"type": "local"},
        ):
            self.route[0] = original | change
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.probe()
        self.execute.assert_not_called()

    def test_untagged_probe_uses_bond_and_rejects_vlan_route(self):
        self.config.pop("vlan_interface")
        with self.assertRaisesRegex(ValueError, "route"):
            self.probe()
        self.execute.assert_not_called()
        self.route[0]["dev"] = "bf-bond"
        result = self.probe()
        self.assertEqual(result["interface"], "bf-bond")
        args = self.execute.call_args.args[0]
        self.assertEqual(args[args.index("-I") + 1], "bf-bond")

    def test_unusable_or_other_subnet_peer_is_rejected(self):
        for peer in (
            "198.51.100.1",
            "198.51.100.0",
            "198.51.100.3",
            "203.0.113.1",
            "::1",
        ):
            with self.subTest(peer=peer), self.assertRaises(ValueError):
                self.probe(peer)
        self.execute.assert_not_called()

    def test_loss_partial_output_or_nonzero_status_cannot_pass(self):
        for code, output in (
            (1, "5 packets transmitted, 5 received, 0% packet loss\n"),
            (0, "5 packets transmitted, 4 received, 20% packet loss\n"),
            (0, "reply received\n"),
        ):
            self.execute.return_value = subprocess.CompletedProcess(
                [], code, output, ""
            )
            with self.subTest(code=code, output=output), self.assertRaises(
                ValueError
            ):
                self.probe()

    def test_restored_or_changed_link_blocks_probe(self):
        self.state["status"] = "restored"
        with self.assertRaisesRegex(ValueError, "ready"):
            self.probe()
        self.state["status"] = "ready"
        self.links["p1"]["mtu"] = 1500
        with self.assertRaisesRegex(ValueError, "MTU/admin"):
            self.probe()
        self.execute.assert_not_called()

    def test_timeout_propagates_as_failure(self):
        self.execute.side_effect = subprocess.TimeoutExpired("ping", 20)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.probe()
