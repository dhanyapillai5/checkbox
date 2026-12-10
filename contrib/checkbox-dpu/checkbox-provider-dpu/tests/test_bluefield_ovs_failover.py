# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only
"""Use the recovery failure matrix against the OVS backend."""

from unittest.mock import patch
import subprocess
import unittest

from test_bluefield_network_failover import FailoverTests
import bluefield_ovs_failover as ovs


class OvsRecoveryTests(FailoverTests):
    def setUp(self):
        super().setUp()
        self.config.pop("bond_interface")
        self.config.pop("vlan_interface")
        self.config.update(bond="test-bond", bridge="bf-test")
        self.state["endpoint"] = {
            "config": {"peer_ip": "198.51.100.2", "mtu": 1500}
        }
        self.preflight = self.enterContext(patch.object(ovs.mtu, "probe"))
        self.enterContext(patch.object(ovs.runtime, "guard"))
        self.enterContext(
            patch.object(ovs.runtime, "owned", return_value=True)
        )
        self.enterContext(
            patch.object(ovs.subprocess, "run", side_effect=self.bond_show)
        )

        self.sleeps = []
        self.failback_after = 0

    def mutate(self, *args):
        super().mutate(*args)
        if args[4] == "up":
            # OVS fails back to the primary after the updelay; emulate it
            # after a number of polls.
            self.pending_failback = self.failback_after

    def bond_show(self, *args, **kwargs):
        if getattr(self, "pending_failback", None) is not None:
            if self.pending_failback == 0:
                self.links["test-bond"]["linkinfo"]["info_data"][
                    "active_slave"
                ] = "p0"
                self.pending_failback = None
            else:
                self.pending_failback -= 1
        active = self.links["test-bond"]["linkinfo"]["info_data"][
            "active_slave"
        ]
        return subprocess.CompletedProcess(
            args,
            0,
            stdout="bond_mode: active-backup\nslave "
            + active
            + ": enabled\n  active slave\n",
        )

    def run_failover(self, maximum=2):
        return ovs.failover(
            self.state,
            maximum,
            lambda s: self.saved.append(dict(s)),
            query=lambda *a: [
                dict(v, ifname=k) for k, v in self.links.items()
            ],
            mutate=self.mutate,
            traffic_factory=lambda *_: self.traffic,
            clock=lambda: self.now,
            sleep=self.sleeps.append,
        )

    def test_final_probe_waits_for_failback_to_restored_member(self):
        self.failback_after = 3
        result = self.run_failover()
        self.assertEqual(result["status"], "passed")
        self.assertEqual(len(self.sleeps), 3)
        self.assertEqual(self.preflight.call_count, 2)

    def test_member_never_active_again_fails_before_final_probe(self):
        self.failback_after = ovs.SETTLE_POLLS + 5
        with self.assertRaisesRegex(ValueError, "did not become active"):
            self.run_failover()
        self.assertEqual(len(self.sleeps), ovs.SETTLE_POLLS)
        self.assertEqual(self.preflight.call_count, 1)
        self.assertEqual(self.state["failover"]["status"], "failed")


class BondObservationTests(unittest.TestCase):
    def test_unrecognised_active_or_mode_is_rejected(self):
        state = {
            "config": {
                "bond": "bf-bond",
                "members": [{"name": "p0"}, {"name": "p1"}],
            }
        }
        with patch.object(ovs.runtime, "guard"), patch.object(
            ovs.runtime, "owned", return_value=True
        ):
            for text in (
                "bond_mode: balance-slb\nslave p0: enabled\n  active slave\n",
                "bond_mode: active-backup\nmember foreign: enabled\n"
                "  active member\n",
            ):
                with patch.object(
                    ovs.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(
                        [], 0, stdout=text
                    ),
                ):
                    with self.assertRaises(ValueError):
                        ovs.Backend(state, lambda *a: [], None, None).active()
