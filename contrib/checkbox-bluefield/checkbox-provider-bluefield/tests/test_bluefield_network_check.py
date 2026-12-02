# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only
"""Check restoration on failures without changing networking."""

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_network_check as check
import test_bluefield_network_trial as capture_tests


class NetworkCheckTests(unittest.TestCase):
    def setUp(self):
        capture_tests.NetworkTrialTests.setUp(self)
        self.state = copy.deepcopy(
            check.trial.capture(self.config, self.net, self.query)
        )
        self.config_path = self.root / "config.json"
        self.config_path.write_text(json.dumps(self.config))
        self.state_path = self.root / "state.json"
        self.capture = Mock(return_value=self.state)
        self.setup = Mock(side_effect=self.ready)
        self.restore = Mock(side_effect=self.restored)

    query = capture_tests.NetworkTrialTests.query

    def ready(self, state, token, persist):
        state["runtime"] = {}
        state["status"] = "ready"
        persist(state)

    def restored(self, state, token, persist):
        state["status"] = "restored"
        state["restored"] = True
        persist(state)

    def run_check(self):
        check.run(
            self.config_path,
            self.state_path,
            self.capture,
            self.setup,
            self.restore,
        )

    def test_success_retains_private_restoration_evidence(self):
        self.run_check()
        self.restore.assert_called_once()
        evidence = json.loads(self.state_path.read_text())
        self.assertTrue(evidence["restored"])
        self.assertEqual(self.state_path.stat().st_mode & 0o777, 0o600)

    def test_setup_failure_still_restores_and_remains_failed(self):
        def fail(state, token, persist):
            self.ready(state, token, persist)
            raise ValueError("setup failed")

        self.setup.side_effect = fail
        with self.assertRaisesRegex(ValueError, "setup failed"):
            self.run_check()
        self.restore.assert_called_once()
        self.assertTrue(json.loads(self.state_path.read_text())["restored"])

    def test_restore_failure_cannot_report_success(self):
        self.restore.side_effect = ValueError("restore failed")
        with self.assertRaisesRegex(ValueError, "restore failed"):
            self.run_check()

    def test_existing_state_is_not_overwritten_or_reused(self):
        self.state_path.write_text("previous run")
        with self.assertRaisesRegex(ValueError, "State path exists"):
            self.run_check()
        self.capture.assert_not_called()
        self.setup.assert_not_called()
        self.assertEqual(self.state_path.read_text(), "previous run")

    def test_capture_failure_never_dispatches_setup(self):
        self.capture.side_effect = ValueError("capture failed")
        with self.assertRaisesRegex(ValueError, "capture failed"):
            self.run_check()
        self.setup.assert_not_called()
        self.restore.assert_not_called()
        self.assertFalse(self.state_path.exists())

    def test_missing_restoration_proof_fails(self):
        self.restore.side_effect = None
        with self.assertRaisesRegex(ValueError, "restoration evidence"):
            self.run_check()

    def test_job_preserves_paths_failure_and_session_evidence_location(self):
        source = (
            Path(__file__).resolve().parents[1] / "units/network/runtime.yaml"
        )
        job = yaml.safe_load(source.read_text())
        fake = self.root / "python3"
        fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\nexit 17\n')
        fake.chmod(0o755)
        env = dict(
            os.environ,
            PATH=str(self.root) + os.pathsep + os.environ["PATH"],
            PLAINBOX_PROVIDER_UNITS="/provider with spaces/units",
            PLAINBOX_SESSION_SHARE="/session with spaces",
            BLUEFIELD_RUNTIME_CONFIG="/inputs with spaces/config.json",
        )
        result = subprocess.run(
            ["sh", "-c", job["command"]],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 17)
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "/provider with spaces/units/../bin/"
                "bluefield_network_check.py",
                "--config",
                "/inputs with spaces/config.json",
                "--state",
                "/session with spaces/bluefield-runtime-state.json",
            ],
        )
        del env["BLUEFIELD_RUNTIME_CONFIG"]
        result = subprocess.run(
            ["sh", "-c", job["command"]],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
