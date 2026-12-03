"""Verify Netplan trial ownership and rollback without changing the host."""

from ipaddress import IPv4Address, IPv4Interface
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import bluefield_netplan_ovs as ovs

CONFIG = {
    "hostname": "sandbird",
    "member": {
        "name": "p0",
        "mac": "02:00:00:00:00:01",
        "pci": "0000:03:00.0",
    },
    "management_peer_ip": "10.20.0.5",
    "management_ip": "10.20.0.6",
    "vlan_id": 200,
    "address": "192.0.2.1/30",
    "peer": "192.0.2.2",
}


class NetplanTrialTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        mock = patch.object(ovs, "NETPLAN", self.directory)
        mock.start()
        self.addCleanup(mock.stop)
        self.before = {
            "config": {"member": CONFIG["member"]},
            "boot_id": "boot",
            "ovs": {"Bridge": {}, "Port": {}},
            "network": {
                "links": [{"ifname": "p0", "flags": ["UP"]}],
                "addresses": [],
            },
        }

    def test_unsafe_netplan_definition_cannot_be_overlaid(self):
        for rows in (
            {"p0": {"dhcp4": True}},
            {"other": {"match": {"macaddress": CONFIG["member"]["mac"]}}},
        ):
            with (
                self.subTest(rows=rows),
                patch.object(
                    ovs,
                    "run",
                    return_value=json.dumps({"network": {"ethernets": rows}}),
                ),
                self.assertRaises(ValueError),
            ):
                ovs.existing_ethernet(CONFIG["member"])

    def test_failed_apply_removes_overlay_and_reapplies_original(self):
        overlays = []

        def run(*args, **_kwargs):
            self.assertEqual(args, ("netplan", "apply"))
            present = list(self.directory.glob("*.yaml"))
            overlays.append(present)
            if len(overlays) == 1:
                self.assertEqual(len(present), 1)
                data = json.loads(present[0].read_text())["network"]
                self.assertEqual(set(data["ethernets"]), {"p0"})
                bridge = next(iter(data["bridges"].values()))
                self.assertEqual(bridge["interfaces"], ["p0"])
                self.assertEqual(
                    bridge["openvswitch"]["fail-mode"], "standalone"
                )
                raise subprocess.CalledProcessError(1, args)

        with (
            patch.object(ovs.runtime, "capture", return_value=self.before),
            patch.object(ovs.runtime, "identity"),
            patch.object(ovs, "existing_ethernet", return_value="p0"),
            patch.object(
                ovs,
                "management",
                return_value={"prefsrc": CONFIG["management_ip"]},
            ),
            patch.object(ovs, "coexistence"),
            patch.object(ovs, "run", side_effect=run),
            patch.object(ovs.ovs, "snapshot", return_value=self.before["ovs"]),
            patch.object(
                ovs.network, "observation", return_value=self.before["network"]
            ),
            patch.object(
                ovs.network, "comparable", side_effect=lambda state: state
            ),
            patch.object(ovs.network, "change"),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            ovs.check(CONFIG)
        self.assertEqual(len(overlays), 2)
        self.assertEqual(overlays[1], [])
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_changed_overlay_is_never_removed_or_applied(self):
        overlay = self.directory / "test.yaml"
        overlay.write_text("foreign")
        with (
            patch.object(ovs.runtime, "identity"),
            patch.object(ovs, "run") as command,
            self.assertRaisesRegex(ValueError, "ownership"),
        ):
            ovs.cleanup(
                overlay, b"ours", self.before, "bridge", "vlan", "owner", {}
            )
        command.assert_not_called()
        self.assertEqual(overlay.read_text(), "foreign")

    def test_waits_for_address_on_new_vlan_before_using_route(self):
        route = {"dst": CONFIG["peer"], "dev": "vlan", "prefsrc": "192.0.2.1"}
        (self.directory / "vlan").touch()
        with (
            patch.object(ovs, "NET", self.directory),
            patch.object(
                ovs,
                "QUERY",
                side_effect=[subprocess.CalledProcessError(2, "ip"), [route]],
            ) as query,
            patch.object(ovs.time, "sleep"),
        ):
            self.assertEqual(
                ovs.wait_route(
                    "vlan",
                    IPv4Address(CONFIG["peer"]),
                    IPv4Interface(CONFIG["address"]),
                ),
                route,
            )
        self.assertEqual(query.call_count, 2)
