# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only
"""OVS bond transactions, ownership and interrupted cleanup without devices."""

import copy
from pathlib import Path
import subprocess
import tempfile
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
    port.update(name="bf-bond", _uuid="bond-id", interfaces="if-bond")
    result["Port"]["bf-bond"] = port
    interface = result["Interface"].pop("p0")
    interface.update(
        name="bf-bond",
        _uuid="if-bond",
        options={"dpdk-lsc-interrupt": "true"},
    )
    result["Interface"]["bf-bond"] = interface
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
        self.enterContext(
            patch.object(runtime.network, "change", side_effect=self.ip)
        )
        self.enterContext(patch.object(runtime.time, "sleep"))
        infiniband = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (infiniband / "mlx5_bond_0").mkdir()
        self.enterContext(patch.object(runtime, "INFINIBAND", infiniband))
        self.restarts = 0
        self.ips = []
        self.kernel = None

    def restart(self):
        self.restarts += 1

    def ip(self, *args):
        """Model the kernel bond and its member attachments."""
        self.ips.append(args)
        if args[:2] == ("link", "add"):
            self.kernel = {
                "ifname": "bf-bond",
                "ifindex": 9,
                "linkinfo": {
                    "info_kind": "bond",
                    "info_data": {"mode": "active-backup"},
                },
            }
        elif args[:2] == ("link", "delete"):
            self.kernel = None
            for row in self.network["links"]:
                row.pop("master", None)
        elif args[4:5] == ("master",):
            row = next(
                r for r in self.network["links"] if r["ifname"] == args[3]
            )
            row["master"] = "bf-bond"
        elif "primary" in args:
            self.kernel["linkinfo"]["info_data"]["primary"] = args[7]

    def query(self, *args):
        if "route" in args:
            return [{"dev": "oob"}]
        return self.network["links"] + ([self.kernel] if self.kernel else [])

    def rows(self, table, columns):
        if table == "Bridge":
            return {"bf-test": {"datapath_id": "0123456789abcdef"}}
        return {
            n: {
                "type": "internal" if n == "bf-test" else "doca",
                "ofport": i + 1,
                "error": [],
            }
            for i, n in enumerate(("bf-test", "bf-bond"))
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

    def test_kernel_bond_is_one_doca_port_with_verified_restore(self):
        runtime.validate(self.current["config"])
        runtime.setup(
            self.current,
            lambda s: None,
            query=self.query,
            restart=self.restart,
        )
        self.assertEqual(self.restarts, 1)
        add = self.commands[0]
        self.assertNotIn("add-bond", add)
        self.assertIn("bf-bond", add)
        self.assertNotIn("p0", add)
        self.assertNotIn("p1", add)
        self.assertEqual(add.count("type=doca"), 1)
        self.assertIn("options:dpdk-lsc-interrupt=true", add)
        self.assertIn("tag=123", add)
        self.assertIn(
            ("link", "set", "dev", "p1", "master", "bf-bond"), self.ips
        )
        self.assertIn("30000", self.ips[-2])
        self.assertEqual(self.current["kernel_bond"]["ifindex"], 9)
        self.assertIn("infiniband", self.current["kernel_bond"])
        runtime.restore(
            self.current,
            lambda s: None,
            query=self.query,
            restart=self.restart,
        )
        self.assertTrue(self.current["restored"])
        self.assertIsNone(self.kernel)
        self.assertIn(
            ("link", "set", "dev", "p1", "address", "00:11:22:33:44:56"),
            self.ips,
        )
        count = len(self.ips)
        runtime.restore(
            self.current,
            lambda s: None,
            query=self.query,
            restart=self.restart,
        )
        self.assertEqual(len(self.ips), count)

    def test_foreign_kernel_bond_member_blocks_restore(self):
        runtime.setup(
            self.current,
            lambda s: None,
            query=self.query,
            restart=self.restart,
        )
        self.network["links"].append({"ifname": "x", "master": "bf-bond"})
        with self.assertRaisesRegex(ValueError, "Foreign attachment"):
            runtime.restore(
                self.current,
                lambda s: None,
                query=self.query,
                restart=self.restart,
            )
        self.assertIsNotNone(self.kernel)

    def test_uncertain_commit_still_restores_whole_bond(self):
        self.failure = subprocess.TimeoutExpired("ovs-vsctl", 20)
        with self.assertRaises(subprocess.TimeoutExpired):
            runtime.setup(
                self.current,
                lambda s: None,
                query=self.query,
                restart=self.restart,
            )
        self.assertTrue(self.current["restored"])
        self.assertEqual(self.db, BASE)

    def test_foreign_member_vlan_or_bond_mode_blocks_deletion(self):
        for table, name, key, value in (
            ("Interface", "bf-bond", "external_ids", {}),
            ("Interface", "bf-bond", "options", {}),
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

    def test_create_bond_polls_until_infiniband_bond_device_appears(self):
        root = Path(self.id())
        checks = [
            ["mlx5_0", "mlx5_1"],
            ["mlx5_bond_0"],
        ]
        sleeps = []
        with patch.object(Path, "is_dir", return_value=True), patch.object(
            Path,
            "iterdir",
            side_effect=lambda: [root / n for n in checks.pop(0)],
        ):
            runtime.create_bond(
                self.current,
                lambda s: None,
                self.query,
                infiniband=root,
                sleep=sleeps.append,
                attempts=3,
            )
        self.assertEqual(sleeps, [1])
        self.assertEqual(
            self.current["kernel_bond"]["infiniband"], ["mlx5_bond_0"]
        )

    def test_software_only_bond_fails_setup_and_restores(self):
        (runtime.INFINIBAND / "mlx5_bond_0").rmdir()
        for name in ("mlx5_0", "mlx5_1"):
            (runtime.INFINIBAND / name).mkdir()
        with self.assertRaisesRegex(ValueError, "Hardware LAG not active"):
            runtime.setup(
                self.current,
                lambda s: None,
                query=self.query,
                restart=self.restart,
            )
        self.assertEqual(
            self.current["kernel_bond"]["infiniband"], ["mlx5_0", "mlx5_1"]
        )
        self.assertNotIn("add-br", [c[0] for c in self.commands])
        self.assertTrue(self.current["restored"])
        self.assertIsNone(self.kernel)


def mlxconfig(current, returncode=0):
    stdout = (
        "Configurations:      Default            Current"
        "            Next Boot\n"
        "*       LAG_RESOURCE_ALLOCATION     DEVICE_DEFAULT(0)     "
        + current
        + "     PRE_ALLOCATION(1)\n"
    )
    return lambda command, **kwargs: subprocess.CompletedProcess(
        command, returncode, stdout, ""
    )


class LagResourceAllocationTests(unittest.TestCase):
    def test_pre_allocation_is_accepted(self):
        self.assertEqual(
            runtime.lag_resource_allocation(
                "0000:03:00.0", mlxconfig("PRE_ALLOCATION(1)")
            ),
            "PRE_ALLOCATION(1)",
        )

    def test_device_default_is_rejected_with_current_value(self):
        with self.assertRaisesRegex(ValueError, r"DEVICE_DEFAULT\(0\)"):
            runtime.lag_resource_allocation(
                "0000:03:00.0", mlxconfig("DEVICE_DEFAULT(0)")
            )

    def test_unreadable_setting_is_rejected(self):
        def missing(command, **kwargs):
            raise FileNotFoundError("mlxconfig")

        for run in (
            mlxconfig("PRE_ALLOCATION(1)", returncode=1),
            lambda command, **kwargs: subprocess.CompletedProcess(
                command, 0, "", ""
            ),
            missing,
        ):
            with self.assertRaisesRegex(ValueError, "Cannot read"):
                runtime.lag_resource_allocation("0000:03:00.0", run)
