# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Native OVS round-trip runner evidence and cleanup checks."""

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_ovs_check as check


class OvsCheckTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root / "config.json"
        self.config.write_text("{}")
        self.path = self.root / "state.json"
        self.state = {"status": "captured", "restored": False}
        self.enterContext(patch.object(check.runtime, "validate"))
        self.capture = self.enterContext(
            patch.object(check.runtime, "capture", return_value=self.state)
        )
        self.setup = self.enterContext(
            patch.object(check.runtime, "setup", side_effect=self.ready)
        )
        self.restore = self.enterContext(
            patch.object(check.runtime, "restore", side_effect=self.restored)
        )

    def ready(self, state, persist):
        self.assertEqual(
            json.loads(self.path.read_text())["status"], "captured"
        )
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        state["status"] = "ready"
        state["initialization"] = {"physical_type": "doca"}
        persist(state)

    def restored(self, state, persist):
        state.update(status="restored", restored=True)
        persist(state)

    def run_check(self):
        check.run(self.config, self.path)

    def test_round_trip_retains_initialization_and_restoration(self):
        self.run_check()
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved, self.state)
        self.assertTrue(saved["restored"])
        self.assertEqual(saved["initialization"]["physical_type"], "doca")
        self.restore.assert_called_once()

    def test_existing_file_or_dangling_symlink_prevents_capture(self):
        self.path.write_text("preserve")
        with self.assertRaisesRegex(ValueError, "exists"):
            self.run_check()
        self.assertEqual(self.path.read_text(), "preserve")
        self.path.unlink()
        self.path.symlink_to(self.root / "missing")
        with self.assertRaisesRegex(ValueError, "exists"):
            self.run_check()
        self.capture.assert_not_called()

    def test_uncertain_setup_and_interrupt_attempt_restore(self):
        for error in (
            ValueError("uncertain setup"),
            KeyboardInterrupt(),
            InterruptedError("terminated"),
        ):
            with self.subTest(error=error):
                self.path.unlink(missing_ok=True)
                self.state = {"status": "captured", "restored": False}
                self.capture.return_value = self.state

                def fail(state, persist):
                    state["status"] = "setting-up"
                    persist(state)
                    raise error

                self.setup.side_effect = fail
                with self.assertRaises(type(error)):
                    self.run_check()
                self.assertTrue(json.loads(self.path.read_text())["restored"])

    def test_already_restored_setup_failure_is_not_restored_twice(self):
        def fail(state, persist):
            state.update(status="restored", restored=True)
            persist(state)
            raise ValueError("setup failed and cleaned up")

        self.setup.side_effect = fail
        with self.assertRaisesRegex(ValueError, "setup failed"):
            self.run_check()
        self.restore.assert_not_called()

    def test_pre_mutation_failure_does_not_authorise_restore(self):
        self.setup.side_effect = ValueError("preflight failed")
        with self.assertRaisesRegex(ValueError, "preflight"):
            self.run_check()
        self.restore.assert_not_called()
        self.assertEqual(
            json.loads(self.path.read_text())["status"], "captured"
        )

    def test_cleanup_failure_or_missing_proof_cannot_pass(self):
        self.restore.side_effect = ValueError("cleanup failed")
        with self.assertRaisesRegex(ValueError, "cleanup failed"):
            self.run_check()
        self.path.unlink()
        self.capture.return_value = copy.deepcopy({"status": "captured"})
        self.restore.side_effect = lambda state, persist: None
        with self.assertRaisesRegex(ValueError, "restoration evidence"):
            self.run_check()


if __name__ == "__main__":
    unittest.main()
