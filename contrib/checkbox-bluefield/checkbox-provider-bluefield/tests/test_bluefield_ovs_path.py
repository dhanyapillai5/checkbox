# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Controller lifecycle composition and cleanup failure behaviour."""

import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_ovs_path as path


class OvsPathTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.state = {"status": "captured"}
        self.endpoint_config = {"mtu": 9000}
        self.saved = []
        self.enterContext(
            patch.object(path.runtime, "capture", return_value=self.state)
        )
        self.validate = self.enterContext(
            patch.object(path.endpoint, "validate")
        )
        self.actions = {}
        for name, module in (
            ("ovs", path.runtime),
            ("ipv6", path.ipv6),
            ("mtu", path.link),
            ("address", path.endpoint),
        ):
            for action in ("setup", "restore"):
                event = name + "-" + action

                def record(*args, event=event):
                    self.events.append(event)

                self.actions[event] = self.enterContext(
                    patch.object(module, action, side_effect=record)
                )

    def persist(self, state):
        self.saved.append(copy.deepcopy(state))

    def configured(self):
        return path.configured({}, self.endpoint_config, self.persist)

    def test_holds_all_layers_then_restores_in_reverse_order(self):
        with self.configured() as state:
            self.assertIs(state, self.state)
            self.assertEqual(
                self.events,
                ["ovs-setup", "ipv6-setup", "mtu-setup", "address-setup"],
            )
            self.events.append("traffic")
        self.assertEqual(
            self.events[-5:],
            [
                "traffic",
                "address-restore",
                "mtu-restore",
                "ipv6-restore",
                "ovs-restore",
            ],
        )
        self.assertEqual(self.saved, [{"status": "captured"}])
        self.assertEqual(self.actions["mtu-setup"].call_args.args[1], 9000)

    def test_traffic_failure_still_restores_every_layer(self):
        with self.assertRaisesRegex(RuntimeError, "traffic"):
            with self.configured():
                raise RuntimeError("traffic failed")
        for name in ("address", "mtu", "ipv6", "ovs"):
            self.actions[name + "-restore"].assert_called_once()

    def test_cleanup_failure_still_attempts_remaining_layers(self):
        self.actions["address-restore"].side_effect = ValueError(
            "address cleanup"
        )
        with self.assertRaisesRegex(ValueError, "address cleanup"):
            with self.configured():
                pass
        for name in ("mtu", "ipv6", "ovs"):
            self.actions[name + "-restore"].assert_called_once()

    def test_setup_failure_unwinds_only_previously_ready_layers(self):
        self.actions["mtu-setup"].side_effect = ValueError("MTU unsupported")
        with self.assertRaisesRegex(ValueError, "MTU unsupported"):
            with self.configured():
                self.fail("Must not yield after failed setup")
        self.actions["address-setup"].assert_not_called()
        self.actions["mtu-restore"].assert_not_called()
        self.assertEqual(self.events[-2:], ["ipv6-restore", "ovs-restore"])

    def test_invalid_endpoint_inputs_fail_before_any_setup(self):
        self.validate.side_effect = ValueError("overlapping subnet")
        with self.assertRaisesRegex(ValueError, "overlapping"):
            with self.configured():
                self.fail("Invalid inputs must not yield")
        self.assertEqual(self.events, [])
        self.assertEqual(self.saved, [])


if __name__ == "__main__":
    unittest.main()
