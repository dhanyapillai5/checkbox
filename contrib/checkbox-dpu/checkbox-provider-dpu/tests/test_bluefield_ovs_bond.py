# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only
"""OVS bond transactions, ownership and interrupted cleanup without devices."""

import copy
import subprocess
import unittest
from unittest.mock import patch

from test_bluefield_ovs_runtime import (
    attached,
    state,
    CONFIG,
    BASE,
    NETWORK,
)
import bluefield_ovs_runtime as runtime


def bond_config():
    result = copy.deepcopy(CONFIG)
    first = result.pop("member")
    result.update(
        members=[
            first,
            {"name": "p1", "mac": "00:11:22:33:44:56", "pci": "0000:03:00.1"},
        ],
        bond="bf-bond",
        primary="p0",
        vlan_id=123,
    )
    return result


def database():
    result = attached()
    result["Bridge"]["bf-test"]["ports"] = [
        ["uuid", "local"],
        ["uuid", "bond-id"],
    ]
    result["Port"]["bf-test"]["tag"] = 123
    port = result["Port"].pop("p0")
    port.update(
        name="bf-bond",
        _uuid="bond-id",
        bond_mode="active-backup",
        other_config={"bond-primary": "p0"},
        interfaces=[["uuid", "if-physical"], ["uuid", "if-second"]],
    )
    result["Port"]["bf-bond"] = port
    second = copy.deepcopy(result["Interface"]["p0"])
    second.update(name="p1", _uuid="if-second")
    result["Interface"]["p1"] = second
    return result


class BondTests(unittest.TestCase):
    def setUp(self):
        self.current = state()
        self.current.update(
            config=bond_config(), kind="ovs-bond", ifindices={"p0": 2, "p1": 3}
        )
        self.current.pop("ifindex")
        self.network = copy.deepcopy(NETWORK)
        self.network["links"].append(
            dict(
                self.network["links"][0],
                ifname="p1",
                ifindex=3,
                address="00:11:22:33:44:56",
            )
        )
        self.current["network"] = self.network
        self.db = copy.deepcopy(BASE)
        self.commands = []
        self.failure = None
        self.enterContext(
            patch.object(
                runtime, "identity", return_value=self.current["config"]
            )
        )
        self.enterContext(
            patch.object(
                runtime,
                "capture",
                side_effect=lambda *a: copy.deepcopy(self.current),
            )
        )
        self.enterContext(
            patch.object(
                runtime.network, "observation", return_value=self.network
            )
        )
        self.enterContext(
            patch.object(runtime.ovs, "snapshot", side_effect=lambda: self.db)
        )
        self.enterContext(
            patch.object(runtime.ovs, "query", side_effect=self.command)
        )
        self.enterContext(
            patch.object(runtime.ovs, "rows", side_effect=self.rows)
        )

    def query(self, *args):
        return [{"dev": "oob"}] if "route" in args else self.network["links"]

    def rows(self, table, columns):
        if table == "Bridge":
            return {"bf-test": {"datapath_id": "0123456789abcdef"}}
        return {
            n: {
                "type": "internal" if n == "bf-test" else "doca",
                "ofport": i + 1,
                "error": [],
            }
            for i, n in enumerate(("bf-test", "p0", "p1"))
        }

    def command(self, *args):
        self.commands.append(args)
        if args[0] == "add-br":
            self.db = database()
            if self.failure:
                raise self.failure
        else:
            self.assertEqual(args, ("--if-exists", "del-br", "bf-test"))
            self.db = copy.deepcopy(BASE)

    def test_atomic_bond_has_doca_members_vlan_and_verified_restore(self):
        runtime.validate(self.current["config"])
        runtime.setup(self.current, lambda s: None, query=self.query)
        self.assertIn("add-bond", self.commands[0])
        self.assertIn("bond_mode=active-backup", self.commands[0])
        self.assertIn("bond_updelay=30000", self.commands[0])
        self.assertEqual(self.commands[0].count("type=doca"), 2)
        self.assertIn("tag=123", self.commands[0])
        runtime.restore(self.current, lambda s: None, query=self.query)
        self.assertTrue(self.current["restored"])

    def test_uncertain_commit_still_restores_whole_bond(self):
        self.failure = subprocess.TimeoutExpired("ovs-vsctl", 20)
        with self.assertRaises(subprocess.TimeoutExpired):
            runtime.setup(self.current, lambda s: None, query=self.query)
        self.assertTrue(self.current["restored"])
        self.assertEqual(self.db, BASE)

    def test_foreign_member_vlan_or_bond_mode_blocks_deletion(self):
        for table, name, key, value in (
            ("Interface", "p1", "external_ids", {}),
            ("Port", "bf-bond", "bond_mode", "balance-slb"),
            ("Port", "bf-test", "tag", 124),
            ("Port", "bf-bond", "interfaces", "foreign"),
        ):
            with self.subTest(key=key):
                self.db = database()
                self.db[table][name][key] = value
                self.current["status"] = "ready"
                with self.assertRaises(ValueError):
                    runtime.restore(
                        self.current, lambda s: None, query=self.query
                    )
                self.assertEqual(self.commands, [])

    def test_duplicate_identity_or_bad_vlan_rejected(self):
        for key in ("name", "mac", "pci"):
            config = bond_config()
            config["members"][1][key] = config["members"][0][key]
            with self.assertRaises(ValueError):
                runtime.validate(config)
        for value in (True, 0, 4095):
            with self.assertRaises(ValueError):
                runtime.validate(dict(bond_config(), vlan_id=value))
