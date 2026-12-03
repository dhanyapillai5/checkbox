# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Recovery CLI locking, state protection and persistence checks."""

import contextlib
import fcntl
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_ovs_restore as restore


class RestoreCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / "state.json"
        self.state.write_text('{"status": "ready"}')
        self.state.chmod(0o600)
        self.enterContext(patch.object(restore.os, "geteuid", return_value=0))
        original = restore.os.fstat

        def metadata(fd):
            return SimpleNamespace(st_mode=original(fd).st_mode, st_uid=0)

        self.enterContext(
            patch.object(restore.os, "fstat", side_effect=metadata)
        )
        self.action = self.enterContext(
            patch.object(restore.path, "restore", side_effect=self.recover)
        )
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def recover(self, state, persist):
        state.update(
            status="restored",
            restored=True,
            path_restoration={"restored": True},
        )
        persist(state)

    def run_cli(self):
        return restore.main(["--state", str(self.state)])

    def test_persists_recovery_result_under_lock(self):
        def recover(state, persist):
            with open(str(self.state) + ".lock", "w") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.recover(state, persist)

        self.action.side_effect = recover
        self.assertEqual(self.run_cli(), 0)
        self.assertTrue(json.loads(self.state.read_text())["restored"])
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)

    def test_busy_lock_does_not_dispatch_cleanup(self):
        with open(str(self.state) + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.run_cli(), 1)
        self.action.assert_not_called()

    def test_non_root_public_symlink_or_invalid_state_is_rejected(self):
        with patch.object(restore.os, "geteuid", return_value=1000):
            self.assertEqual(self.run_cli(), 1)
        self.state.chmod(0o644)
        self.assertEqual(self.run_cli(), 1)
        self.state.chmod(0o600)
        self.state.write_text("invalid JSON")
        self.assertEqual(self.run_cli(), 1)
        self.state.unlink()
        self.state.symlink_to(self.root / "missing")
        self.assertEqual(self.run_cli(), 1)
        self.action.assert_not_called()

    def test_cleanup_error_or_missing_evidence_cannot_pass(self):
        self.action.side_effect = ValueError("ownership changed")
        self.assertEqual(self.run_cli(), 1)
        self.action.side_effect = lambda state, persist: None
        self.assertEqual(self.run_cli(), 1)


if __name__ == "__main__":
    unittest.main()
