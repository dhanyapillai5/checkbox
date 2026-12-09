# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Saved-state CLI validation without running traffic."""

import contextlib
import fcntl
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_ovs_mtu as mtu


class OvsMtuCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "state.json"
        self.path.write_text('{"status": "ready"}')
        self.path.chmod(0o600)
        self.enterContext(patch.object(mtu.os, "geteuid", return_value=0))
        # Unit tests can run under a non-root account.
        original_fstat = mtu.os.fstat

        def metadata(fd):
            actual = original_fstat(fd)
            from types import SimpleNamespace

            return SimpleNamespace(st_mode=actual.st_mode, st_uid=0)

        self.enterContext(patch.object(mtu.os, "fstat", side_effect=metadata))
        self.probe = self.enterContext(
            patch.object(
                mtu, "probe", return_value={"status": "passed", "received": 5}
            )
        )
        self.stdout = self.enterContext(
            contextlib.redirect_stdout(io.StringIO())
        )
        self.stderr = self.enterContext(
            contextlib.redirect_stderr(io.StringIO())
        )

    def run_cli(self):
        return mtu.main(["--state", str(self.path)])

    def test_reads_state_and_emits_machine_readable_measurement(self):
        self.assertEqual(self.run_cli(), 0)
        self.probe.assert_called_once_with({"status": "ready"})
        prefix = "OVS MTU evidence: "
        self.assertTrue(self.stdout.getvalue().startswith(prefix))
        self.assertEqual(
            json.loads(self.stdout.getvalue()[len(prefix) :]),
            {"status": "passed", "received": 5},
        )

    def test_non_root_public_symlink_or_directory_state_cannot_probe(self):
        with patch.object(mtu.os, "geteuid", return_value=1000):
            self.assertEqual(self.run_cli(), 1)
        self.path.chmod(0o644)
        self.assertEqual(self.run_cli(), 1)
        self.path.unlink()
        self.path.symlink_to(self.root / "missing")
        self.assertEqual(self.run_cli(), 1)
        self.path.unlink()
        self.path.mkdir()
        self.assertEqual(self.run_cli(), 1)
        self.probe.assert_not_called()

    def test_busy_state_lock_blocks_probe(self):
        with open(str(self.path) + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.run_cli(), 1)
        self.probe.assert_not_called()

    def test_invalid_json_and_probe_timeout_cannot_emit_pass(self):
        self.path.write_text("invalid")
        self.assertEqual(self.run_cli(), 1)
        self.probe.assert_not_called()
        self.path.write_text("{}")
        self.probe.side_effect = subprocess.TimeoutExpired("ping", 20)
        self.assertEqual(self.run_cli(), 1)
        self.assertEqual(self.stdout.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
