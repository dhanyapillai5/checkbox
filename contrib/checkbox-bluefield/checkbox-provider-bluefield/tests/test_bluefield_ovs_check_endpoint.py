# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Optional complete endpoint round-trip checks without network access."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_ovs_check as check


class EndpointRoundTripTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root / "ovs.json"
        self.endpoint = self.root / "endpoint.json"
        self.state_path = self.root / "state.json"
        self.config.write_text("{}")
        self.endpoint.write_text('{"mtu": 1500}')
        self.state = {"status": "captured", "restored": False}
        self.enterContext(
            patch.object(check.runtime, "validate", return_value={})
        )
        self.enterContext(
            patch.object(check.runtime, "capture", return_value=self.state)
        )
        self.validation = self.enterContext(
            patch.object(
                check.endpoint,
                "validate",
                side_effect=lambda config, state: config,
            )
        )
        self.setup = self.enterContext(
            patch.object(check.path, "setup", side_effect=self.ready)
        )
        self.restore = self.enterContext(
            patch.object(check.path, "restore", side_effect=self.restored)
        )

    def ready(self, state, settings, persist):
        self.assertEqual(settings, {"mtu": 1500})
        self.assertEqual(
            json.loads(self.state_path.read_text())["status"], "captured"
        )
        state.update(status="ready", path_setup={"status": "ready"})
        persist(state)

    def restored(self, state, persist):
        state.update(status="restored", restored=True)
        persist(state)

    def run_check(self):
        check.run(self.config, self.state_path, self.endpoint)

    def test_complete_local_round_trip_retains_readiness_and_cleanup(self):
        self.run_check()
        self.setup.assert_called_once()
        self.restore.assert_called_once()
        saved = json.loads(self.state_path.read_text())
        self.assertTrue(saved["restored"])
        self.assertEqual(saved["path_setup"]["status"], "ready")

    def test_invalid_endpoint_does_not_create_state_or_mutate(self):
        self.validation.side_effect = ValueError("invalid subnet")
        with self.assertRaisesRegex(ValueError, "invalid subnet"):
            self.run_check()
        self.assertFalse(self.state_path.exists())
        self.setup.assert_not_called()

    def test_missing_path_readiness_triggers_cleanup(self):
        def partial(state, settings, persist):
            state["status"] = "ready"
            persist(state)

        self.setup.side_effect = partial
        with self.assertRaisesRegex(ValueError, "ready OVS path"):
            self.run_check()
        self.restore.assert_called_once()


if __name__ == "__main__":
    unittest.main()
