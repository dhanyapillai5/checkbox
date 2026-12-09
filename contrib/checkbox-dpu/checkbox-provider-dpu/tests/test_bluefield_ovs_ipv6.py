# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""IPv6 lifecycle checks without accessing kernel network settings."""

import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_ovs_ipv6 as ipv6


class OvsIpv6Tests(unittest.TestCase):
    def setUp(self):
        self.state = {
            "status": "ready",
            "restored": False,
            "config": {"bridge": "bf-test"},
        }
        self.link = {"ifindex": 8, "flags": []}
        self.addresses = []
        self.value = "0"
        self.saved = []
        self.file = Mock()
        self.file.read_text.side_effect = lambda: self.value
        self.file.write_text.side_effect = self.write
        self.enterContext(
            patch.object(ipv6, "setting", return_value=self.file)
        )
        self.enterContext(
            patch.object(
                ipv6.endpoint,
                "observe",
                return_value=(self.link, self.addresses),
            )
        )

    def write(self, text):
        self.value = text.strip()

    def persist(self, state):
        self.saved.append(copy.deepcopy(state))

    def test_round_trip_and_retry_preserve_original_setting(self):
        for original in ("0", "1"):
            with self.subTest(original=original):
                self.state.pop("ovs_ipv6", None)
                self.value = original
                ipv6.setup(self.state, self.persist)
                self.assertEqual(self.value, "1")
                self.assertEqual(
                    self.saved[-2]["ovs_ipv6"]["status"], "setting-up"
                )
                ipv6.restore(self.state, self.persist)
                self.assertEqual(self.value, original)
                self.assertTrue(self.state["ovs_ipv6"]["restored"])
                ipv6.restore(self.state, self.persist)

    def test_up_or_numbered_port_prevents_any_change(self):
        self.link["flags"] = ["UP"]
        with self.assertRaisesRegex(ValueError, "down, unnumbered"):
            ipv6.setup(self.state, self.persist)
        self.link["flags"] = []
        self.addresses.append({"local": "fe80::1"})
        with self.assertRaises(ValueError):
            ipv6.setup(self.state, self.persist)
        self.file.write_text.assert_not_called()

    def test_uncertain_write_restores_original(self):
        def write(text):
            self.write(text)
            if text == "1\n":
                raise InterruptedError("uncertain write")

        self.file.write_text.side_effect = write
        with self.assertRaises(InterruptedError):
            ipv6.setup(self.state, self.persist)
        self.assertEqual(self.value, "0")
        self.assertTrue(self.state["ovs_ipv6"]["restored"])

    def test_replaced_interface_or_active_endpoint_blocks_restoration(self):
        ipv6.setup(self.state, self.persist)
        self.file.write_text.reset_mock()
        self.link["ifindex"] = 99
        with self.assertRaisesRegex(ValueError, "identity"):
            ipv6.restore(self.state, self.persist)
        self.link["ifindex"] = 8
        self.state["endpoint"] = {"restored": False}
        with self.assertRaisesRegex(ValueError, "endpoint addressing"):
            ipv6.restore(self.state, self.persist)
        self.file.write_text.assert_not_called()
        self.assertFalse(self.state["ovs_ipv6"]["restored"])


if __name__ == "__main__":
    unittest.main()
