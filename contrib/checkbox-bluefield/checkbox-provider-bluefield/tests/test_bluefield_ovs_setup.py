# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Saved-state setup readiness and failed-setup recovery checks."""

import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_ovs_path as path


class SavedSetupTests(unittest.TestCase):
    def setUp(self):
        self.state = {"status": "captured", "restored": False}
        self.saved = []
        self.events = []
        self.enterContext(patch.object(path.endpoint, "validate"))
        self.actions = {}
        for key, module in (
            ("bridge", path.runtime),
            ("ovs_ipv6", path.ipv6),
            ("ovs_mtu", path.link),
            ("endpoint", path.endpoint),
        ):

            def setup(state, *args, key=key):
                self.events.append(key)
                target = (
                    state if key == "bridge" else state.setdefault(key, {})
                )
                target.update(status="ready", restored=False)

            self.actions[key] = self.enterContext(
                patch.object(module, "setup", side_effect=setup)
            )
        self.recovery = self.enterContext(patch.object(path, "restore"))

    def persist(self, state):
        self.saved.append(copy.deepcopy(state))

    def setup_path(self):
        path.setup(self.state, {"mtu": 9000}, self.persist)

    def test_leaves_verified_path_ready_without_automatic_cleanup(self):
        self.setup_path()
        self.assertEqual(
            self.events, ["bridge", "ovs_ipv6", "ovs_mtu", "endpoint"]
        )
        self.assertEqual(self.saved[0]["path_setup"]["status"], "setting-up")
        self.assertEqual(self.state["path_setup"]["status"], "ready")
        self.recovery.assert_not_called()

    def test_partial_failure_and_interrupt_request_recorded_recovery(self):
        for error in (
            ValueError("MTU unsupported"),
            InterruptedError("stopped"),
        ):
            self.state = {"status": "captured", "restored": False}
            self.recovery.reset_mock()
            self.actions["ovs_mtu"].side_effect = error
            with self.assertRaises(type(error)):
                self.setup_path()
            self.recovery.assert_called_once()
            self.assertEqual(self.state["path_setup"]["status"], "failed")

    def test_pre_mutation_failure_does_not_authorise_recovery(self):
        self.actions["bridge"].side_effect = ValueError("network drift")
        with self.assertRaisesRegex(ValueError, "network drift"):
            self.setup_path()
        self.recovery.assert_not_called()

    def test_missing_ready_evidence_is_failure(self):
        self.actions["endpoint"].side_effect = (
            lambda state, *args: state.update(
                endpoint={"status": "setting-up", "restored": False}
            )
        )
        with self.assertRaisesRegex(ValueError, "Missing ready"):
            self.setup_path()
        self.recovery.assert_called_once()

    def test_used_state_is_rejected_without_setup(self):
        self.state["endpoint"] = {"status": "restored"}
        with self.assertRaisesRegex(ValueError, "unused captured"):
            self.setup_path()
        self.assertEqual(self.events, [])
        self.assertEqual(self.saved, [])


if __name__ == "__main__":
    unittest.main()
