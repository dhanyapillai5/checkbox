# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Setup command state preservation and dispatch checks."""

import contextlib
import fcntl
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_ovs_setup as setup


class SetupCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root / "config.json"
        self.endpoint = self.root / "endpoint.json"
        self.state = self.root / "state.json"
        self.config.write_text("{}")
        self.endpoint.write_text('{"mtu": 9000}')
        self.enterContext(patch.object(setup.os, "geteuid", return_value=0))
        self.enterContext(
            patch.object(setup.runtime, "validate", return_value={})
        )
        self.capture = self.enterContext(
            patch.object(
                setup.runtime, "capture", return_value={"status": "captured"}
            )
        )
        self.validation = self.enterContext(
            patch.object(setup.endpoint, "validate")
        )
        self.action = self.enterContext(
            patch.object(setup.path, "setup", side_effect=self.ready)
        )
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def ready(self, state, settings, persist):
        self.assertEqual(
            json.loads(self.state.read_text())["status"], "captured"
        )
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(settings, {"mtu": 9000})
        with open(str(self.state) + ".lock", "w") as lock:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state.update(status="ready", path_setup={"status": "ready"})
        persist(state)

    def run_cli(self):
        return setup.main(
            [
                "--config",
                str(self.config),
                "--endpoint",
                str(self.endpoint),
                "--state",
                str(self.state),
            ]
        )

    def test_capture_is_private_and_persisted_before_locked_setup(self):
        self.assertEqual(self.run_cli(), 0)
        self.assertEqual(
            json.loads(self.state.read_text())["path_setup"],
            {"status": "ready"},
        )

    def test_existing_state_or_symlink_is_preserved(self):
        self.state.write_text("original")
        self.assertEqual(self.run_cli(), 1)
        self.assertEqual(self.state.read_text(), "original")
        self.state.unlink()
        self.state.symlink_to(self.root / "missing")
        self.assertEqual(self.run_cli(), 1)
        self.capture.assert_not_called()

    def test_invalid_inputs_fail_before_state_creation_or_setup(self):
        self.validation.side_effect = ValueError("overlapping subnet")
        self.assertEqual(self.run_cli(), 1)
        self.assertFalse(self.state.exists())
        self.action.assert_not_called()

    def test_setup_failure_retains_latest_journal(self):
        def fail(state, settings, persist):
            state.update(status="restore-failed")
            persist(state)
            raise ValueError("cleanup needs inspection")

        self.action.side_effect = fail
        self.assertEqual(self.run_cli(), 1)
        self.assertEqual(
            json.loads(self.state.read_text())["status"], "restore-failed"
        )

    def test_non_root_busy_lock_or_missing_readiness_cannot_pass(self):
        with patch.object(setup.os, "geteuid", return_value=1000):
            self.assertEqual(self.run_cli(), 1)
        with open(str(self.state) + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.run_cli(), 1)
        self.action.assert_not_called()
        self.action.side_effect = lambda *args: None
        self.assertEqual(self.run_cli(), 1)


if __name__ == "__main__":
    unittest.main()
