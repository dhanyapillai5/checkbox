# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise timed recovery and member restoration with simulated networking."""

import copy
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_network_failover as failover


class FailoverTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "bond_interface": "test-bond",
            "vlan_interface": "test-vlan",
            "members": [{"name": "p0"}, {"name": "p1"}],
        }
        self.state = {
            "config": self.config,
            "status": "ready",
            "boot_id": "boot",
        }
        self.links = {
            "test-bond": {"linkinfo": {"info_data": {"active_slave": "p0"}}},
            "p0": {"flags": ["UP"], "master": "test-bond"},
            "p1": {"flags": ["UP"], "master": "test-bond"},
        }
        self.enterContext(patch.object(failover.runtime, "identity"))
        self.enterContext(
            patch.object(
                failover.runtime, "owned_links", return_value=self.links
            )
        )
        self.preflight = self.enterContext(patch.object(failover.mtu, "probe"))
        self.now = 0
        self.sequence = 0
        self.no_recovery = False
        self.wrong_backup = False
        self.down_error = False
        self.up_error = False
        self.interrupted = False
        self.actions = []
        self.traffic = Mock()
        self.traffic.replies.side_effect = self.replies
        self.saved = []

    def replies(self):
        self.now += 0.1
        self.sequence += 1
        if self.interrupted and self.actions:
            raise KeyboardInterrupt
        if self.no_recovery and self.actions:
            return []
        return [self.sequence]

    def mutate(self, *args):
        self.actions.append(args)
        name, action = args[3], args[4]
        self.links[name]["flags"] = ["UP"] if action == "up" else []
        if action == "down":
            if not self.wrong_backup:
                self.links["test-bond"]["linkinfo"]["info_data"][
                    "active_slave"
                ] = "p1"
            if self.down_error:
                raise subprocess.TimeoutExpired("ip", 30)
        if action == "up" and self.up_error:
            raise ValueError("member restore failed")

    def run_failover(self, maximum=2):
        return failover.failover(
            self.state,
            "198.51.100.2",
            maximum,
            lambda value: self.saved.append(copy.deepcopy(value)),
            query=Mock(),
            mutate=self.mutate,
            traffic_factory=lambda *_: self.traffic,
            clock=lambda: self.now,
        )

    def test_backup_recovery_is_timed_with_continuous_traffic(self):
        result = self.run_failover()
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["faulted_member"], "p0")
        self.assertEqual(result["backup_member"], "p1")
        self.assertLessEqual(result["recovery_seconds"], 2)
        self.assertEqual(len(result["reply_sequences"]), 3)
        self.assertTrue(result["member_restored"])
        self.assertEqual([a[-1] for a in self.actions], ["down", "up"])
        self.assertEqual(self.preflight.call_count, 2)
        self.traffic.close.assert_called_once()

    def test_missing_replies_fails_but_restores_member(self):
        self.no_recovery = True
        with self.assertRaisesRegex(ValueError, "did not recover"):
            self.run_failover()
        self.assertTrue(self.state["failover"]["member_restored"])
        self.assertEqual(self.actions[-1][-1], "up")

    def test_replies_without_backup_activation_cannot_pass(self):
        self.wrong_backup = True
        with self.assertRaisesRegex(ValueError, "did not recover"):
            self.run_failover()
        self.assertTrue(self.state["failover"]["member_restored"])

    def test_ambiguous_down_command_still_attempts_up(self):
        self.down_error = True
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_failover()
        self.assertEqual([a[-1] for a in self.actions], ["down", "up"])
        self.traffic.close.assert_called_once()

    def test_restore_failure_cannot_report_success(self):
        self.up_error = True
        with self.assertRaisesRegex(ValueError, "member restore failed"):
            self.run_failover()
        self.assertEqual(self.state["failover"]["status"], "failed")
        self.assertFalse(self.state["failover"]["member_restored"])
        self.traffic.close.assert_called_once()

    def test_interruption_restores_member_and_stops_traffic(self):
        self.interrupted = True
        with self.assertRaises(KeyboardInterrupt):
            self.run_failover()
        self.assertEqual(self.actions[-1][-1], "up")
        self.traffic.close.assert_called_once()

    def test_bad_limit_or_failed_preflight_cannot_change_network(self):
        for value in (True, 0, float("nan"), 31):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.run_failover(value)
        self.preflight.side_effect = ValueError("wrong runtime path")
        with self.assertRaisesRegex(ValueError, "wrong runtime path"):
            self.run_failover()
        self.assertEqual(self.actions, [])

    def test_baseline_loss_never_disables_a_member(self):
        def lost():
            self.now += 1
            return []

        self.traffic.replies.side_effect = lost
        with self.assertRaisesRegex(ValueError, "baseline"):
            self.run_failover()
        self.assertEqual(self.actions, [])
        self.traffic.close.assert_called_once()

    def test_queued_or_duplicate_sequences_cannot_prove_recovery(self):
        def stale():
            self.now += 0.1
            if not self.actions:
                self.sequence += 1
            return [self.sequence]

        self.traffic.replies.side_effect = stale
        with self.assertRaisesRegex(ValueError, "did not recover"):
            self.run_failover()
        self.assertTrue(self.state["failover"]["member_restored"])

    def test_failed_post_restore_mtu_probe_keeps_failure_evidence(self):
        self.preflight.side_effect = [None, ValueError("MTU lost")]
        with self.assertRaisesRegex(ValueError, "MTU lost"):
            self.run_failover()
        self.assertEqual(self.state["failover"]["status"], "failed")
        self.assertTrue(self.state["failover"]["member_restored"])
