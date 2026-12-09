# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Saved-state path recovery ordering and failure evidence."""

import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_ovs_path as path


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.state = {"status": "ready", "restored": False}
        self.events = []
        self.saved = []
        self.actions = {}
        for key, module in (
            ("endpoint", path.endpoint),
            ("ovs_mtu", path.link),
            ("ovs_ipv6", path.ipv6),
            ("bridge", path.runtime),
        ):
            if key != "bridge":
                self.state[key] = {"status": "ready", "restored": False}

            def restore(state, *args, key=key):
                self.events.append(key)
                target = state if key == "bridge" else state[key]
                target.update(status="restored", restored=True)

            self.actions[key] = self.enterContext(
                patch.object(module, "restore", side_effect=restore)
            )

    def persist(self, state):
        self.saved.append(copy.deepcopy(state))

    def test_reverse_order_and_complete_evidence(self):
        path.restore(self.state, self.persist)
        self.assertEqual(
            self.events, ["endpoint", "ovs_mtu", "ovs_ipv6", "bridge"]
        )
        self.assertTrue(self.state["path_restoration"]["restored"])
        self.assertEqual(
            self.saved[0]["path_restoration"]["status"], "restoring"
        )

    def test_failed_dependency_preserves_lower_layers_and_retry_resumes(self):
        action = self.actions["ovs_mtu"]
        original = action.side_effect
        action.side_effect = ValueError("foreign MTU")
        with self.assertRaisesRegex(ValueError, "foreign MTU"):
            path.restore(self.state, self.persist)
        self.assertEqual(self.events, ["endpoint"])
        self.assertFalse(self.state["path_restoration"]["restored"])
        action.side_effect = original
        path.restore(self.state, self.persist)
        self.assertEqual(
            self.events, ["endpoint", "ovs_mtu", "ovs_ipv6", "bridge"]
        )

    def test_missing_layers_are_skipped_after_partial_setup(self):
        del self.state["endpoint"]
        del self.state["ovs_mtu"]
        path.restore(self.state, self.persist)
        self.assertEqual(self.events, ["ovs_ipv6", "bridge"])

    def test_missing_cleanup_proof_blocks_bridge_removal(self):
        self.actions["endpoint"].side_effect = None
        with self.assertRaisesRegex(
            ValueError, "Missing restoration evidence"
        ):
            path.restore(self.state, self.persist)
        self.actions["bridge"].assert_not_called()

    def test_already_removed_bridge_is_reverified_without_deleted_links(self):
        self.state.update(status="restored", restored=True)
        path.restore(self.state, self.persist)
        self.assertEqual(self.events, ["bridge"])

    def test_interrupted_fault_recovers_member_before_removing_endpoint(self):
        self.state["config"] = {"members": [{"name": "p0"}, {"name": "p1"}]}
        self.state["failover"] = {
            "status": "member-down",
            "member": "p0",
            "member_restored": False,
        }
        with patch.object(path.runtime, "guard"), patch.object(
            path.runtime, "owned", return_value=True
        ):
            path.restore(
                self.state,
                self.persist,
                query=lambda *a: [{"ifname": "p0", "flags": ["UP"]}],
                mutate=lambda *a: self.events.append("member-up"),
            )
        self.assertEqual(self.events[0], "member-up")
        self.assertTrue(self.state["failover"]["member_restored"])


if __name__ == "__main__":
    unittest.main()
