# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Offline tests of OVS MTU intent, uncertain changes and restoration."""

import copy
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_ovs_link as link


class OvsLinkTests(unittest.TestCase):
    def setUp(self):
        self.state = {
            "status": "ready",
            "restored": False,
            "config": {"bridge": "bf-test"},
        }
        self.row = {
            "name": "bf-test",
            "_uuid": "internal-id",
            "mtu_request": [],
            "mtu": 1500,
            "error": [],
        }
        self.saved = []
        self.failure = None
        self.enterContext(patch.object(link.runtime, "guard"))
        self.owned = self.enterContext(
            patch.object(link.runtime, "owned", return_value=True)
        )
        self.enterContext(
            patch.object(
                link.ovs,
                "rows",
                side_effect=lambda *a: {"bf-test": copy.deepcopy(self.row)},
            )
        )
        self.command = self.enterContext(
            patch.object(link.ovs, "query", side_effect=self.mutate)
        )

    def persist(self, state):
        self.saved.append(copy.deepcopy(state))

    def mutate(self, *args):
        if args[0] == "clear":
            self.row.update(mtu_request=[], mtu=1500)
        else:
            mtu = int(args[-1].split("=")[1])
            self.row.update(mtu_request=mtu, mtu=mtu)
            if mtu == 9000 and self.failure:
                raise self.failure

    def test_round_trip_retains_intent_and_restores_unset_request(self):
        link.setup(self.state, 9000, self.persist)
        self.assertEqual(self.saved[0]["ovs_mtu"]["status"], "setting-up")
        self.assertEqual(self.row["mtu"], 9000)
        link.restore(self.state, self.persist)
        self.assertEqual(self.row["mtu_request"], [])
        self.assertEqual(self.row["mtu"], 1500)
        self.assertTrue(self.state["ovs_mtu"]["restored"])
        link.restore(self.state, self.persist)

    def test_explicit_original_request_is_restored(self):
        self.row["mtu_request"] = 1500
        link.setup(self.state, 9000, self.persist)
        link.restore(self.state, self.persist)
        self.assertEqual(self.row["mtu_request"], 1500)

    def test_timeout_after_change_restores_original_mtu(self):
        self.failure = subprocess.TimeoutExpired("ovs-vsctl", 30)
        with self.assertRaises(subprocess.TimeoutExpired):
            link.setup(self.state, 9000, self.persist)
        self.assertTrue(self.state["ovs_mtu"]["restored"])
        self.assertEqual(self.row["mtu"], 1500)

    def test_unapplied_mtu_cannot_pass_and_original_is_restored(self):
        def mutate(*args):
            self.mutate(*args)
            if self.row["mtu_request"] == 9000:
                self.row["mtu"] = 1500

        self.command.side_effect = mutate
        with self.assertRaisesRegex(ValueError, "did not initialize"):
            link.setup(self.state, 9000, self.persist)
        self.assertTrue(self.state["ovs_mtu"]["restored"])

    def test_foreign_request_or_replacement_prevents_mutation(self):
        link.setup(self.state, 9000, self.persist)
        for key, value in (("mtu_request", 2000), ("_uuid", "replacement")):
            original = self.row[key]
            self.row[key] = value
            self.command.reset_mock()
            with self.assertRaisesRegex(ValueError, "changed"):
                link.restore(self.state, self.persist)
            self.command.assert_not_called()
            self.assertFalse(self.state["ovs_mtu"]["restored"])
            self.row[key] = original

    def test_invalid_mtu_or_missing_owned_bridge_prevents_change(self):
        for value in (True, "9000", 1279, 9217):
            with self.assertRaises(ValueError):
                link.setup(self.state, value, self.persist)
        self.owned.return_value = False
        with self.assertRaisesRegex(ValueError, "owned"):
            link.setup(self.state, 9000, self.persist)
        self.command.assert_not_called()

    def test_unrestored_endpoint_blocks_mtu_restore(self):
        link.setup(self.state, 9000, self.persist)
        self.state["endpoint"] = {"restored": False}
        self.command.reset_mock()
        with self.assertRaisesRegex(ValueError, "endpoint addressing"):
            link.restore(self.state, self.persist)
        self.command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
