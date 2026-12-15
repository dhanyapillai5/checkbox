# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Offline lifecycle checks; no OVS service or network devices are used."""

import copy
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_ovs_runtime as runtime  # noqa: E402

CONFIG = {
    "hostname": "sandbird",
    "member": {
        "name": "p0",
        "mac": "00:11:22:33:44:55",
        "pci": "0000:03:00.0",
    },
    "bridge": "bf-test",
    "policy": {
        "datapath_type": "netdev",
        "other_config": {"doca-init": "true"},
    },
    "management_peer_ip": "192.0.2.10",
}
NETWORK = {
    "links": [
        {
            "ifname": "p0",
            "ifindex": 2,
            "address": "00:11:22:33:44:55",
            "mtu": 1500,
            "flags": [],
        }
    ],
    "addresses": [{"ifname": "p0", "ifindex": 2, "addr_info": []}],
    "routes": [],
    "rules": [],
    "ipv6_routes": [],
    "ipv6_rules": [],
}
BASE = {
    "Open_vSwitch": {
        "global": {"_uuid": "global", "other_config": {"doca-init": "true"}}
    },
    "Bridge": {},
    "Port": {},
    "Interface": {},
}


def state():
    return {
        "schema_version": 1,
        "kind": "ovs-physical",
        "status": "captured",
        "config": copy.deepcopy(CONFIG),
        "network": copy.deepcopy(NETWORK),
        "ovs": copy.deepcopy(BASE),
        "owner": "test-owner",
        "ifindex": 2,
        "management_interfaces": ["oob", "tmfifo"],
        "restored": False,
    }


def attached():
    result = copy.deepcopy(BASE)
    marker = {"checkbox-owner": "test-owner"}
    result["Bridge"]["bf-test"] = {
        "_uuid": "bridge-id",
        "name": "bf-test",
        "datapath_type": "netdev",
        "external_ids": marker,
        "ports": [["uuid", "local"], ["uuid", "physical"]],
    }
    for name, identity, kind in (
        ("bf-test", "local", "internal"),
        ("p0", "physical", "doca"),
    ):
        result["Port"][name] = {
            "_uuid": identity,
            "name": name,
            "external_ids": marker,
            "interfaces": "if-" + identity,
            "bond_mode": [],
            "tag": [],
            "trunks": [],
        }
        result["Interface"][name] = {
            "_uuid": "if-" + identity,
            "name": name,
            "type": kind,
            "options": {},
            "external_ids": marker,
        }
    return result


class PhysicalOvsLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.current = state()
        self.database = copy.deepcopy(BASE)
        self.events = []
        self.saved = []
        patches = [
            patch.object(runtime, "identity", return_value=CONFIG),
            patch.object(
                runtime.network,
                "observation",
                return_value=copy.deepcopy(NETWORK),
            ),
            patch.object(
                runtime.ovs,
                "snapshot",
                side_effect=lambda: copy.deepcopy(self.database),
            ),
            patch.object(runtime.ovs, "query", side_effect=self.command),
            patch.object(runtime.ovs, "rows", side_effect=self.rows),
            patch.object(runtime, "capture", side_effect=lambda *a: state()),
        ]
        self.mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.failure = None
        self.bad_port = False

    def query(self, *args):
        if args == ("-d", "-j", "link", "show"):
            return copy.deepcopy(NETWORK["links"])
        if args == ("-j", "-4", "route", "get", "192.0.2.10"):
            return [{"dev": "oob"}]
        self.fail("Unexpected ip query: " + repr(args))

    def persist(self, value):
        self.saved.append(copy.deepcopy(value))
        self.events.append(value["status"])

    def command(self, *args):
        self.events.append(args[0])
        if args[0] == "add-br":
            self.database = attached()
            if self.failure:
                raise self.failure
        elif args == ("--if-exists", "del-br", "bf-test"):
            self.database = copy.deepcopy(BASE)
        else:
            self.fail("Unexpected OVS mutation: " + repr(args))

    def rows(self, table, columns):
        if table == "Bridge":
            return {
                "bf-test": {
                    "name": "bf-test",
                    "datapath_id": "0123456789abcdef",
                }
            }
        return {
            name: {
                "name": name,
                "type": kind,
                "ofport": -1 if self.bad_port else index,
                "error": [],
            }
            for name, kind, index in (
                ("bf-test", "internal", 1),
                ("p0", "doca", 2),
            )
        }

    def setup_bridge(self):
        runtime.setup(self.current, self.persist, query=self.query)

    def restore_bridge(self):
        runtime.restore(self.current, self.persist, query=self.query)

    def test_round_trip_journals_before_atomic_doca_create(self):
        self.setup_bridge()
        self.assertEqual(self.current["status"], "ready")
        self.assertEqual(self.events[:2], ["setting-up", "add-br"])
        args = self.mocks[3].call_args.args
        self.assertIn("type=doca", args)
        self.assertIn("datapath_type=netdev", args)
        self.assertNotIn("Open_vSwitch", args)
        self.assertEqual(
            self.current["initialization"]["interfaces"]["p0"]["ofport"], 2
        )
        self.restore_bridge()
        self.assertTrue(self.current["restored"])
        self.assertEqual(self.database, BASE)
        self.restore_bridge()  # retry is idempotent

    def test_timeout_after_commit_and_interrupt_restore(self):
        for failure in (
            subprocess.TimeoutExpired("ovs-vsctl", 30),
            KeyboardInterrupt(),
            InterruptedError("terminated"),
        ):
            with self.subTest(failure=failure):
                self.current = state()
                self.failure = failure
                with self.assertRaises(type(failure)):
                    self.setup_bridge()
                self.assertTrue(self.current["restored"])
                self.assertEqual(self.database, BASE)

    def test_failed_attachment_cannot_be_ready(self):
        self.bad_port = True
        with self.assertRaisesRegex(ValueError, "initialize"):
            self.setup_bridge()
        self.assertTrue(self.current["restored"])

    def test_changed_network_or_ovs_prevents_mutation(self):
        for kind in ("network", "ovs"):
            with self.subTest(kind=kind):
                self.current = state()
                self.current[kind]["unexpected"] = True
                if kind == "network":
                    self.current[kind]["links"][0]["mtu"] = 9000
                with self.assertRaisesRegex(ValueError, "changed since"):
                    self.setup_bridge()
        self.mocks[3].assert_not_called()

    def test_foreign_owner_port_or_interface_blocks_cleanup(self):
        for table, name, key, value in (
            ("Bridge", "bf-test", "external_ids", {}),
            ("Bridge", "bf-test", "ports", "foreign"),
            ("Port", "p0", "interfaces", "foreign"),
            ("Interface", "p0", "type", "system"),
        ):
            with self.subTest(table=table, key=key):
                self.current = state()
                self.current["status"] = "ready"
                self.database = attached()
                self.database[table][name][key] = value
                with self.assertRaises(ValueError):
                    self.restore_bridge()
                self.assertEqual(self.current["status"], "restore-failed")
                self.assertFalse(self.current["restored"])
        self.mocks[3].assert_not_called()

    def test_foreign_bridge_address_blocks_deletion(self):
        self.setup_bridge()
        observed = copy.deepcopy(NETWORK)
        observed["addresses"].append(
            {
                "ifname": "bf-test",
                "addr_info": [{"local": "192.0.2.5", "prefixlen": 24}],
            }
        )
        self.mocks[1].return_value = observed
        with self.assertRaisesRegex(ValueError, "Foreign network"):
            self.restore_bridge()
        self.assertIn("bf-test", self.database["Bridge"])

    def test_missing_bridge_with_orphan_or_preserved_drift_fails(self):
        for table in ("Interface", "Open_vSwitch"):
            with self.subTest(table=table):
                self.database = copy.deepcopy(BASE)
                self.database[table]["foreign"] = {"name": "foreign"}
                self.current["status"] = "ready"
                with self.assertRaisesRegex(ValueError, "orphan"):
                    self.restore_bridge()
        self.mocks[3].assert_not_called()

    def test_restore_resets_physical_mtu_after_detaching_from_ovs(self):
        self.setup_bridge()
        observed = copy.deepcopy(NETWORK)
        observed["links"][0]["mtu"] = 1550
        self.mocks[1].return_value = observed

        def change(*args):
            self.assertEqual(self.database, BASE)
            self.assertEqual(args, ("link", "set", "dev", "p0", "mtu", "1500"))
            observed["links"][0]["mtu"] = 1500

        with patch.object(runtime.network, "change", side_effect=change) as ip:
            self.restore_bridge()
            self.assertTrue(self.current["restored"])
            self.restore_bridge()
            ip.assert_called_once()

    def test_restoration_mismatch_cannot_pass_and_can_be_retried(self):
        self.setup_bridge()
        changed = copy.deepcopy(NETWORK)
        changed["links"][0]["mtu"] = 9000
        self.mocks[1].return_value = changed
        with patch.object(runtime.network, "change"):
            with self.assertRaisesRegex(ValueError, "not restored"):
                self.restore_bridge()
        self.assertFalse(self.current["restored"])
        self.mocks[1].return_value = NETWORK
        self.restore_bridge()
        self.assertTrue(self.current["restored"])

    def test_management_loss_or_replaced_member_blocks_setup(self):
        for response in ([{"dev": "p0"}], []):

            def query(*args):
                if args[:4] == ("-j", "-4", "route", "get"):
                    return response
                return []

            with self.assertRaises(ValueError):
                runtime.setup(self.current, self.persist, query=query)
        self.mocks[3].assert_not_called()

    def test_context_restores_after_caller_failure(self):
        with patch.object(runtime, "capture", return_value=self.current):
            with self.assertRaisesRegex(RuntimeError, "traffic"):
                with runtime.configured(
                    CONFIG, self.persist, query=self.query
                ) as ready:
                    self.assertEqual(ready["status"], "ready")
                    raise RuntimeError("traffic failed")
        self.assertTrue(self.current["restored"])

    def test_ready_state_cannot_be_used_for_a_second_setup(self):
        self.setup_bridge()
        with self.assertRaisesRegex(ValueError, "unused captured"):
            self.setup_bridge()

    def test_reject_invalid_configuration(self):
        for update in (
            {"bridge": "p0"},
            {"bridge": "bad name"},
            {"management_peer_ip": "127.0.0.1"},
            {
                "policy": {
                    "datapath_type": "netdev",
                    "other_config": {"doca-init": "false"},
                }
            },
        ):
            with self.subTest(update=update), self.assertRaises(ValueError):
                runtime.validate({**CONFIG, **update})
        self.assertEqual(runtime.validate(CONFIG), CONFIG)


VF_CONFIG = {**CONFIG, "representor": "pf0vf0", "hw_offload": True}


def vf_attached(vlan=None):
    result = attached()
    marker = {"checkbox-owner": "test-owner"}
    result["Bridge"]["bf-test"]["ports"].append(["uuid", "vf"])
    result["Port"]["pf0vf0"] = {
        "_uuid": "vf",
        "name": "pf0vf0",
        "external_ids": marker,
        "interfaces": "if-vf",
        "bond_mode": [],
        "tag": [] if vlan is None else vlan,
        "trunks": [],
    }
    if vlan is not None:
        result["Port"]["bf-test"]["tag"] = vlan
    result["Interface"]["pf0vf0"] = {
        "_uuid": "if-vf",
        "name": "pf0vf0",
        "type": "doca",
        "options": {},
        "external_ids": marker,
    }
    result["Open_vSwitch"]["global"]["other_config"]["hw-offload"] = "true"
    return result


class RepresentorOffloadLifecycleTests(PhysicalOvsLifecycleTests):
    """Bridge with a VF representor and run-owned hw-offload."""

    vlan = None

    def setUp(self):
        super().setUp()
        self.restarts = 0
        self.config = dict(VF_CONFIG)
        if self.vlan is not None:
            self.config["vlan_id"] = self.vlan
        self.current = self.vf_state()
        self.mocks[0].return_value = self.config

    def vf_state(self):
        value = state()
        value["config"] = dict(self.config)
        value["hw_offload_change"] = True
        return value

    def restart(self):
        self.restarts += 1

    def command(self, *args):
        self.events.append(args[0])
        other = self.database["Open_vSwitch"]["global"]["other_config"]
        if args == (
            "set",
            "Open_vSwitch",
            ".",
            "other_config:hw-offload=true",
        ):
            other["hw-offload"] = "true"
        elif args == (
            "remove",
            "Open_vSwitch",
            ".",
            "other_config",
            "hw-offload",
        ):
            other.pop("hw-offload", None)
        elif args[0] == "add-br":
            self.database = vf_attached(self.vlan)
            if self.failure:
                raise self.failure
        elif args == ("--if-exists", "del-br", "bf-test"):
            offload = other.get("hw-offload")
            self.database = copy.deepcopy(BASE)
            if offload:
                self.database["Open_vSwitch"]["global"]["other_config"][
                    "hw-offload"
                ] = offload
        else:
            self.fail("Unexpected OVS mutation: " + repr(args))

    def rows(self, table, columns):
        result = super().rows(table, columns)
        if table == "Interface":
            result["pf0vf0"] = {
                "name": "pf0vf0",
                "type": "doca",
                "ofport": 3,
                "error": [],
            }
        return result

    def setup_bridge(self):
        runtime.setup(
            self.current, self.persist, query=self.query, restart=self.restart
        )

    def restore_bridge(self):
        runtime.restore(
            self.current, self.persist, query=self.query, restart=self.restart
        )

    def test_round_trip_journals_before_atomic_doca_create(self):
        self.setup_bridge()
        self.assertEqual(self.current["status"], "ready")
        # Offload intent is journalled before the global change is made.
        self.assertEqual(
            self.events[:4], ["setting-up", "setting-up", "set", "add-br"]
        )
        self.assertTrue(self.saved[1]["hw_offload_set"])
        add = [c.args for c in self.mocks[3].call_args_list][1]
        self.assertIn("pf0vf0", add)
        self.assertIn(
            "tag=[]" if self.vlan is None else "tag=" + str(self.vlan), add
        )
        self.assertIn("pf0vf0", self.current["initialization"]["interfaces"])
        self.restore_bridge()
        self.assertTrue(self.current["restored"])
        self.assertFalse(self.current["hw_offload_set"])
        self.assertEqual(self.restarts, 2)
        self.assertEqual(self.database, BASE)
        self.restore_bridge()
        self.assertEqual(self.restarts, 2)

    def test_existing_offload_is_left_unchanged(self):
        BASE_ON = copy.deepcopy(BASE)
        BASE_ON["Open_vSwitch"]["global"]["other_config"][
            "hw-offload"
        ] = "true"
        self.database = copy.deepcopy(BASE_ON)
        self.current["ovs"] = copy.deepcopy(BASE_ON)
        self.current["hw_offload_change"] = False
        self.setup_bridge()
        self.restore_bridge()
        self.assertEqual(self.restarts, 0)
        self.assertEqual(self.database, BASE_ON)

    def test_timeout_after_commit_and_interrupt_restore(self):
        for failure in (
            subprocess.TimeoutExpired("ovs-vsctl", 30),
            KeyboardInterrupt(),
        ):
            with self.subTest(failure=failure):
                self.current = self.vf_state()
                self.database = copy.deepcopy(BASE)
                self.failure = failure
                with self.assertRaises(type(failure)):
                    self.setup_bridge()
                self.assertTrue(self.current["restored"])
                self.assertEqual(self.database, BASE)

    def test_failed_attachment_cannot_be_ready(self):
        self.bad_port = True
        with self.assertRaisesRegex(ValueError, "initialize"):
            self.setup_bridge()
        self.assertTrue(self.current["restored"])
        self.assertEqual(self.database, BASE)

    def test_foreign_owner_port_or_interface_blocks_cleanup(self):
        self.current["status"] = "ready"
        self.current["hw_offload_set"] = True
        self.database = vf_attached(self.vlan)
        self.database["Port"]["pf0vf0"]["tag"] = 999
        with self.assertRaises(ValueError):
            self.restore_bridge()
        self.assertEqual(self.current["status"], "restore-failed")

    def test_foreign_bridge_address_blocks_deletion(self):
        self.skipTest("Covered by the physical-path lifecycle")

    def test_restoration_mismatch_cannot_pass_and_can_be_retried(self):
        self.skipTest("Covered by the physical-path lifecycle")

    def test_context_restores_after_caller_failure(self):
        self.skipTest("Covered by the physical-path lifecycle")

    def test_changed_network_or_ovs_prevents_mutation(self):
        self.skipTest("Covered by the physical-path lifecycle")

    def test_missing_bridge_with_orphan_or_preserved_drift_fails(self):
        self.skipTest("Covered by the physical-path lifecycle")

    def test_management_loss_or_replaced_member_blocks_setup(self):
        self.skipTest("Covered by the physical-path lifecycle")

    def test_ready_state_cannot_be_used_for_a_second_setup(self):
        self.skipTest("Covered by the physical-path lifecycle")

    def test_reject_invalid_configuration(self):
        for update in (
            {"representor": "p1"},
            {"representor": "pf0vf"},
            {"hw_offload": False},
            {
                "members": [CONFIG["member"], CONFIG["member"]],
                "bond": "b",
                "primary": "p0",
            },
        ):
            with self.subTest(update=update), self.assertRaises(ValueError):
                runtime.validate({**VF_CONFIG, **update})
        self.assertEqual(runtime.validate(VF_CONFIG), VF_CONFIG)


class TaggedRepresentorOffloadLifecycleTests(RepresentorOffloadLifecycleTests):
    vlan = 100


class RestartOvsTests(unittest.TestCase):
    def test_restart_waits_for_database(self):
        results = iter([1, 1, 0])
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(
                command, 0 if command[0] == "systemctl" else next(results)
            )

        runtime.restart_ovs(run=run, sleep=lambda s: None)
        self.assertEqual(
            calls[0], ["systemctl", "restart", "openvswitch-switch"]
        )
        self.assertEqual(len(calls), 4)

    def test_restart_without_database_fails(self):
        def run(command, **kwargs):
            return subprocess.CompletedProcess(command, 1)

        with self.assertRaisesRegex(ValueError, "did not return"):
            runtime.restart_ovs(run=run, sleep=lambda s: None, attempts=2)


class PhysicalOvsCaptureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.net = self.root / "net"
        port = self.net / "p0"
        port.mkdir(parents=True)
        device = self.root / CONFIG["member"]["pci"]
        device.mkdir()
        (port / "device").symlink_to(device)
        (port / "phys_port_name").write_text("p0\n")
        self.drivers = {
            "p0": {"driver": "mlx5_core"},
            "oob": {"driver": "mlxbf_gige"},
            "tmfifo": {"driver": "virtio_net", "parent_driver": "bf-tmfifo"},
        }
        self.network = copy.deepcopy(NETWORK)
        self.database = copy.deepcopy(BASE)
        self.route = [{"dev": "oob"}]
        self.ipv6 = "1"
        read_text = Path.read_text

        def read(path, *args, **kwargs):
            if re.fullmatch(
                r"/proc/sys/net/ipv6/conf/p[01]/disable_ipv6", str(path)
            ):
                return self.ipv6
            return read_text(path, *args, **kwargs)

        self.enterContext(patch.object(Path, "read_text", read))
        self.enterContext(
            patch.object(
                runtime.socket, "gethostname", return_value="sandbird"
            )
        )
        self.enterContext(
            patch.object(
                runtime.trial, "discover_interfaces", return_value=self.drivers
            )
        )
        self.enterContext(
            patch.object(
                runtime.network,
                "observation",
                side_effect=lambda q: self.network,
            )
        )
        self.enterContext(
            patch.object(
                runtime.ovs, "snapshot", side_effect=lambda: self.database
            )
        )

    def capture(self):
        return runtime.capture(CONFIG, self.net, lambda *args: self.route)

    def test_capture_retains_original_ovs_network_and_device_identity(self):
        captured = self.capture()
        self.assertEqual(captured["status"], "captured")
        self.assertEqual(captured["network"], NETWORK)
        self.assertEqual(captured["ovs"], BASE)
        self.assertEqual(captured["ifindex"], 2)
        runtime.identity(captured, self.net)
        captured["boot_id"] = "different-boot"
        with self.assertRaisesRegex(ValueError, "identity changed"):
            runtime.identity(captured, self.net)

    def test_addressed_ipv6_enabled_or_attached_port_is_rejected(self):
        self.network["addresses"][0]["addr_info"] = [{"local": "192.0.2.1"}]
        with self.assertRaisesRegex(ValueError, "unused"):
            self.capture()
        self.network = copy.deepcopy(NETWORK)
        self.ipv6 = "0"
        with self.assertRaisesRegex(ValueError, "IPv6-disabled"):
            self.capture()
        self.ipv6 = "1"
        (self.net / "p0" / "upper_bond0").touch()
        with self.assertRaisesRegex(ValueError, "unused"):
            self.capture()

    def test_ovs_collision_policy_mismatch_or_management_loss_is_rejected(
        self,
    ):
        self.database["Interface"]["p0"] = {"name": "p0"}
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.capture()
        self.database = copy.deepcopy(BASE)
        self.database["Open_vSwitch"]["global"]["other_config"] = {}
        with self.assertRaisesRegex(ValueError, "policy mismatch"):
            self.capture()
        self.database = copy.deepcopy(BASE)
        self.route = [{"dev": "p0"}]
        with self.assertRaisesRegex(ValueError, "management"):
            self.capture()

    def test_vf_representor_must_exist_unused_and_records_offload(self):
        rep = self.net / "pf0vf0"
        rep.mkdir()
        (rep / "phys_port_name").write_text("pf0vf0\n")
        self.drivers["pf0vf0"] = {"driver": "mlx5_core"}
        self.network["links"].append(
            {"ifname": "pf0vf0", "ifindex": 7, "address": "aa:bb:cc:dd:ee:ff"}
        )
        captured = runtime.capture(VF_CONFIG, self.net, lambda *a: self.route)
        self.assertEqual(captured["representor_ifindex"], 7)
        self.assertTrue(captured["hw_offload_change"])
        (rep / "master").touch()
        with self.assertRaisesRegex(ValueError, "unused VF representor"):
            runtime.capture(VF_CONFIG, self.net, lambda *a: self.route)
        (rep / "master").unlink()
        del self.drivers["pf0vf0"]
        with self.assertRaisesRegex(ValueError, "representor missing"):
            runtime.capture(VF_CONFIG, self.net, lambda *a: self.route)

    def test_representor_or_pci_identity_mismatch_is_rejected(self):
        (self.net / "p0" / "phys_port_name").write_text("pf0hpf")
        with self.assertRaisesRegex(ValueError, "identity changed"):
            self.capture()
        (self.net / "p0" / "phys_port_name").write_text("p0")
        (self.net / "p0" / "device").unlink()
        (self.net / "p0" / "device").symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, "identity changed"):
            self.capture()

    def test_bond_capture_requires_firmware_lag_allocation(self):
        port = self.net / "p1"
        port.mkdir()
        device = self.root / "0000:03:00.1"
        device.mkdir()
        (port / "device").symlink_to(device)
        (port / "phys_port_name").write_text("p1\n")
        self.drivers["p1"] = {"driver": "mlx5_core"}
        self.network["links"].append(
            dict(
                NETWORK["links"][0],
                ifname="p1",
                ifindex=3,
                address="00:11:22:33:44:56",
            )
        )
        self.network["addresses"].append(
            {"ifname": "p1", "ifindex": 3, "addr_info": []}
        )
        config = copy.deepcopy(CONFIG)
        config.update(
            members=[
                config.pop("member"),
                {
                    "name": "p1",
                    "mac": "00:11:22:33:44:56",
                    "pci": "0000:03:00.1",
                },
            ],
            bond="bf-bond",
            primary="p0",
        )
        with patch.object(
            runtime,
            "lag_resource_allocation",
            return_value="PRE_ALLOCATION(1)",
        ) as check:
            captured = runtime.capture(config, self.net, lambda *a: self.route)
        check.assert_called_once_with("0000:03:00.0")
        self.assertEqual(
            captured["lag_resource_allocation"], "PRE_ALLOCATION(1)"
        )
        with patch.object(
            runtime,
            "lag_resource_allocation",
            side_effect=ValueError("LAG_RESOURCE_ALLOCATION=1"),
        ):
            with self.assertRaisesRegex(ValueError, "ALLOCATION=1"):
                runtime.capture(config, self.net, lambda *a: self.route)
        self.assertEqual(self.database, BASE)


if __name__ == "__main__":
    unittest.main()
