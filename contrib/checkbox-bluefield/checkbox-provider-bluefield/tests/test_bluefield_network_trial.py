# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only
"""Validate original-state capture without touching DPU networking."""

import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_network_trial as trial


class NetworkTrialTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.net = self.root / "net"
        self.net.mkdir()
        self.config = {
            "hostname": "sandbird",
            "token": "12345678-1234-1234-1234-123456789abc",
            "members": [
                {
                    "name": "p0",
                    "mac": "02:00:00:00:00:01",
                    "pci": "0000:03:00.0",
                },
                {
                    "name": "p1",
                    "mac": "02:00:00:00:00:02",
                    "pci": "0000:03:00.1",
                },
            ],
            "primary": "p0",
            "bond_interface": "bf-test-bond",
            "vlan_interface": "bf-test-vlan",
            "vlan_id": 200,
            "mtu": 9000,
            "address": "198.51.100.1/30",
            "management_peer_ip": "10.241.0.10",
        }
        self.links = []
        self.drivers = {
            "oob_net0": {"driver": "mlxbf_gige", "parent_driver": None},
            "tmfifo_net0": {
                "driver": "virtio_net",
                "parent_driver": "bf-tmfifo",
            },
        }
        for index, member in enumerate(self.config["members"], 1):
            path = self.net / member["name"]
            path.mkdir()
            device = self.root / member["pci"]
            device.mkdir()
            (path / "device").symlink_to(device)
            (path / "phys_port_name").write_text("p{}\n".format(index - 1))
            self.drivers[member["name"]] = {
                "driver": "mlx5_core",
                "parent_driver": None,
            }
            self.links.append(
                {
                    "ifname": member["name"],
                    "ifindex": index,
                    "address": member["mac"],
                    "mtu": 1500,
                    "flags": ["UP"],
                }
            )
        self.addresses = [
            {
                "ifname": "oob_net0",
                "addr_info": [
                    {"local": "10.241.0.3", "prefixlen": 24},
                ],
            }
        ]
        self.route = [{"dev": "oob_net0", "prefsrc": "10.241.0.3"}]
        self.addresses += [
            {
                "ifname": row["ifname"],
                "ifindex": row["ifindex"],
                "addr_info": [],
            }
            for row in self.links
        ]
        self.queries = []
        self.enterContext(
            patch.object(trial.socket, "gethostname", return_value="sandbird")
        )
        self.discovery = self.enterContext(
            patch.object(
                trial, "discover_interfaces", return_value=self.drivers
            )
        )

    def query(self, *args):
        self.queries.append(args)
        if "link" in args:
            return self.links
        if "address" in args:
            return self.addresses
        if "get" in args:
            return self.route
        return [{"fixture": "retained"}]

    def capture(self):
        return trial.capture(self.config, self.net, self.query)

    def test_capture_retains_inputs_identity_and_original_network_evidence(
        self,
    ):
        state = self.capture()
        self.assertEqual(state["status"], "captured")
        self.assertEqual(state["config"], self.config)
        self.assertEqual(state["links"], self.links)
        self.assertEqual(state["addresses"], self.addresses)
        self.assertEqual(state["management_route"], self.route)
        self.assertEqual(state["identities"]["p0"]["pci"], "0000:03:00.0")
        self.assertEqual(state["routes"], [{"fixture": "retained"}])
        self.assertEqual(state["rules"], [{"fixture": "retained"}])
        self.assertTrue(state["boot_id"])
        self.assertTrue(state["kernel"])
        self.assertTrue(all("show" in q or "get" in q for q in self.queries))

    def test_unknown_host_or_ambiguous_management_prevents_collection(self):
        with patch.object(trial.socket, "gethostname", return_value="shabba"):
            with self.assertRaisesRegex(ValueError, "hostname"):
                self.capture()
        self.drivers["another-oob"] = self.drivers["oob_net0"]
        with self.assertRaisesRegex(ValueError, "uniquely discovered"):
            self.capture()
        self.assertEqual(self.queries, [])

    def test_management_route_or_existing_names_block_capture(self):
        self.route[0]["dev"] = "p0"
        with self.assertRaisesRegex(ValueError, "Management route"):
            self.capture()
        self.route[0]["dev"] = "oob_net0"
        self.links.append({"ifname": "bf-test-bond"})
        with self.assertRaisesRegex(ValueError, "collide"):
            self.capture()

    def test_member_identity_existing_master_and_representor_are_rejected(
        self,
    ):
        original = copy.deepcopy(self.links[0])
        for change in (
            {"address": "02:00:00:00:00:99"},
            {"master": "ovs-system"},
            {"linkinfo": {"info_slave_kind": "bond"}},
        ):
            self.links[0] = original | change
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.capture()
        self.links[0] = original
        (self.net / "p0/phys_port_name").write_text("pf0hpf\n")
        with self.assertRaisesRegex(ValueError, "physical BlueField port"):
            self.capture()

    def test_overlapping_existing_subnet_is_rejected(self):
        self.addresses.append(
            {
                "ifname": "other",
                "addr_info": [
                    {"local": "198.51.100.2", "prefixlen": 24},
                ],
            }
        )
        with self.assertRaisesRegex(ValueError, "overlaps"):
            self.capture()

    def test_missing_original_member_address_record_blocks_capture(self):
        self.addresses = [r for r in self.addresses if r["ifname"] != "p0"]
        with self.assertRaisesRegex(
            ValueError, "Incomplete original member state"
        ):
            self.capture()

    def test_configuration_rejects_invalid_inputs_without_observing_host(self):
        original = self.config
        for change in (
            {"vlan_id": True},
            {"primary": "unknown"},
            {"bond_interface": "p0"},
            {"address": "198.51.100.0/30"},
            {"address": "10.241.0.1/24"},
            {"token": "invalid"},
        ):
            self.config = original | change
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.capture()
        self.discovery.assert_not_called()

    def test_state_file_is_exclusive_and_private(self):
        config_path, state_path = (
            self.root / "config.json",
            self.root / "state.json",
        )
        config_path.write_text(json.dumps(self.config))
        argv = [
            "trial",
            "--config",
            str(config_path),
            "--state",
            str(state_path),
        ]
        with patch.object(sys, "argv", argv), patch.object(
            trial, "capture", return_value={"status": "captured"}
        ) as capture:
            self.assertEqual(trial.main(), 0)
            self.assertEqual(os.stat(state_path).st_mode & 0o777, 0o600)
            self.assertEqual(trial.main(), 1)
            capture.assert_called_once()
            self.assertEqual(
                json.loads(state_path.read_text()), {"status": "captured"}
            )
