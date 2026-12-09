# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise interruption, ownership and restoration with fake ip."""

import copy
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_network_runtime as runtime
import test_bluefield_network_trial as capture_tests


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        capture_tests.NetworkTrialTests.setUp(self)
        self.events = []
        self.fail_after = None
        self.calls = 0
        self.state = runtime.trial.capture(self.config, self.net, self.query)
        self.state = copy.deepcopy(self.state)
        self.original = copy.deepcopy(self.state)
        self.original_read = Path.read_text

        def read(path, *args, **kwargs):
            if path.name == "disable_ipv6":
                return "1\n"
            return self.original_read(path, *args, **kwargs)

        self.enterContext(patch.object(Path, "read_text", read))

    def query(self, *args):
        if "link" in args:
            return copy.deepcopy(self.links)
        if "address" in args:
            rows = self.addresses
            if "dev" in args:
                rows = [r for r in rows if r["ifname"] == args[-1]]
            return copy.deepcopy(rows)
        if "get" in args:
            return copy.deepcopy(self.route)
        return [{"fixture": "retained"}]

    def persist(self, state):
        self.events.append(("save", copy.deepcopy(state)))

    def mutate(self, *args):
        self.calls += 1
        self.events.append(("ip", args))
        if args[:2] == ("link", "add"):
            name = args[args.index("name") + 1]
            kind = args[args.index("type") + 1]
            row = {
                "ifname": name,
                "ifindex": 10 + len(self.links),
                "mtu": 1500,
                "flags": [],
                "address": "02:00:00:00:00:01",
                "linkinfo": {"info_kind": kind, "info_data": {}},
            }
            if kind == "bond":
                row["linkinfo"]["info_data"]["mode"] = "active-backup"
            else:
                # iproute2 JSON names a same-namespace parent; it only
                # emits link_index when the parent name is unresolvable.
                row["link"] = args[args.index("link", 2) + 1]
                row["linkinfo"]["info_data"]["id"] = int(args[-1])
            self.links.append(row)
            self.addresses.append(
                {"ifname": name, "ifindex": row["ifindex"], "addr_info": []}
            )
        elif args[:2] == ("link", "delete"):
            name = args[-1]
            self.links = [r for r in self.links if r["ifname"] != name]
            self.addresses = [r for r in self.addresses if r["ifname"] != name]
            for row in self.links:
                if row.get("master") == name:
                    row.pop("master")
        elif args[:2] == ("link", "set"):
            name = args[3]
            row = next(r for r in self.links if r["ifname"] == name)
            key, value = args[4], args[-1]
            if key in ("up", "down"):
                row["flags"] = ["UP"] if key == "up" else []
            elif key == "mtu":
                row["mtu"] = int(value)
            elif key in ("master", "address"):
                row[key] = value
            elif key == "type":
                row["linkinfo"]["info_data"]["primary"] = value
        elif args[:2] == ("address", "add"):
            address, prefix = args[2].split("/")
            next(r for r in self.addresses if r["ifname"] == args[-1])[
                "addr_info"
            ].append({"local": address, "prefixlen": int(prefix)})
        else:
            raise AssertionError("Unexpected mutation: " + repr(args))
        if self.calls == self.fail_after:
            self.fail_after = None
            raise subprocess.TimeoutExpired("ip", 30)

    def test_parent_index_resolves_named_or_indexed_parent(self):
        links = {"bond": {"ifindex": 9}}
        self.assertEqual(runtime.parent_index({"link": "bond"}, links), 9)
        self.assertEqual(runtime.parent_index({"link_index": 7}, links), 7)
        self.assertIsNone(runtime.parent_index({"link": "absent"}, links))
        self.assertIsNone(runtime.parent_index({}, links))

    def setup(self):
        runtime.setup(
            self.state,
            self.persist,
            self.net,
            self.query,
            self.mutate,
        )

    def restore(self):
        runtime.restore(
            self.state,
            self.persist,
            self.net,
            self.query,
            self.mutate,
        )

    def test_setup_then_restore_proves_original_configuration(self):
        self.setup()
        self.assertEqual(self.state["status"], "ready")
        self.assertFalse(self.state["restored"])
        self.assertEqual(self.events[0][0], "save")
        self.restore()
        self.assertTrue(self.state["restored"])
        self.assertEqual(self.state["status"], "restored")
        self.assertEqual(
            runtime.comparable(self.state["restoration"]),
            runtime.comparable(self.original),
        )
        self.restore()
        self.assertTrue(self.state["restored"])

    def untagged(self):
        self.config.pop("vlan_id")
        self.config.pop("vlan_interface")
        self.state = copy.deepcopy(
            runtime.trial.capture(self.config, self.net, self.query)
        )
        self.original = copy.deepcopy(self.state)

    def test_untagged_bond_owns_address_and_restores_without_vlan(self):
        self.untagged()
        self.setup()
        bond = self.config["bond_interface"]
        self.assertEqual(self.state["runtime"]["created"], [bond])
        self.assertTrue(
            next(r for r in self.addresses if r["ifname"] == bond)["addr_info"]
        )
        self.restore()
        self.assertEqual(
            runtime.comparable(self.state["restoration"]),
            runtime.comparable(self.original),
        )

    def test_untagged_ambiguous_setup_mutations_restore_original_state(self):
        self.untagged()
        self.test_each_ambiguous_setup_mutation_is_undone()

    def test_each_ambiguous_setup_mutation_is_undone(self):
        # Each command takes effect, then times out with an unknown outcome.
        links, addresses = copy.deepcopy(self.links), copy.deepcopy(
            self.addresses
        )
        self.setup()
        count = self.calls
        for index in range(1, count + 1):
            with self.subTest(command=index):
                self.links = copy.deepcopy(links)
                self.addresses = copy.deepcopy(addresses)
                self.state = copy.deepcopy(self.original)
                self.calls = 0
                self.fail_after = index
                with self.assertRaises(subprocess.TimeoutExpired):
                    self.setup()
                self.assertEqual(self.state["status"], "restored")
                self.assertTrue(self.state["restored"])

    def test_capture_drift_and_addressed_members_prevent_mutation(self):
        self.links[0]["mtu"] = 1600
        with self.assertRaisesRegex(ValueError, "changed since capture"):
            self.setup()
        self.assertEqual(self.calls, 0)
        self.links[0]["mtu"] = 1500
        self.addresses[1]["addr_info"] = [
            {"local": "192.0.2.1", "prefixlen": 30}
        ]
        self.state = runtime.trial.capture(self.config, self.net, self.query)
        with self.assertRaisesRegex(ValueError, "address-free"):
            self.setup()
        self.assertEqual(self.calls, 0)

    def test_boot_mismatch_cannot_authorise_changes(self):
        self.state["boot_id"] = "other-boot"
        with self.assertRaisesRegex(ValueError, "identity changed"):
            self.setup()
        self.assertEqual(self.calls, 0)

    def test_missing_or_recreated_interface_index_blocks_cleanup(self):
        self.setup()
        bond = next(
            r
            for r in self.links
            if r["ifname"] == self.config["bond_interface"]
        )
        original = copy.deepcopy(bond)
        for changes in ({"ifindex": None}, {"ifindex": 99}):
            bond.update(original | changes)
            calls = self.calls
            with self.subTest(changes=changes), self.assertRaisesRegex(
                ValueError, "ownership changed"
            ):
                self.restore()
            self.assertEqual(self.calls, calls)
            self.assertFalse(self.state["restored"])

    def test_cleanup_detects_global_drift_without_overwriting_it(self):
        self.setup()
        self.addresses[0]["addr_info"][0]["local"] = "10.241.0.4"
        with self.assertRaisesRegex(ValueError, "not restored"):
            self.restore()
        self.assertEqual(self.state["status"], "restore-failed")
        self.assertFalse(self.state["restored"])
        self.assertEqual(
            self.addresses[0]["addr_info"][0]["local"], "10.241.0.4"
        )

    def test_unrecorded_created_interface_is_not_adopted_for_cleanup(self):
        self.setup()
        self.state["runtime"]["indices"].pop(self.config["bond_interface"])
        calls = self.calls
        with self.assertRaisesRegex(ValueError, "ownership changed"):
            self.restore()
        self.assertEqual(self.calls, calls)
        self.assertFalse(self.state["restored"])

    def test_interrupted_cleanup_can_be_retried(self):
        self.setup()
        self.fail_after = self.calls + 1
        with self.assertRaises(subprocess.TimeoutExpired):
            self.restore()
        self.assertFalse(self.state["restored"])
        self.restore()
        self.assertTrue(self.state["restored"])

    def test_management_route_loss_blocks_cleanup(self):
        self.setup()
        self.route[0]["dev"] = "p0"
        calls = self.calls
        with self.assertRaisesRegex(ValueError, "management route lost"):
            self.restore()
        self.assertEqual(self.calls, calls)
        self.assertFalse(self.state["restored"])

    def test_foreign_bond_slave_blocks_deletion(self):
        self.setup()
        self.links.append(
            {
                "ifname": "foreign",
                "ifindex": 99,
                "master": self.config["bond_interface"],
            }
        )
        calls = self.calls
        with self.assertRaisesRegex(ValueError, "Foreign attachment"):
            self.restore()
        self.assertEqual(self.calls, calls)
        self.assertFalse(self.state["restored"])

    def test_foreign_temporary_address_blocks_deletion(self):
        self.setup()
        next(
            r
            for r in self.addresses
            if r["ifname"] == self.config["vlan_interface"]
        )["addr_info"].append({"local": "203.0.113.1", "prefixlen": 24})
        calls = self.calls
        with self.assertRaisesRegex(ValueError, "Foreign address"):
            self.restore()
        self.assertEqual(self.calls, calls)
        self.assertFalse(self.state["restored"])
