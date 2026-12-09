"""Collect bounded evidence during one traffic command."""

import signal
import subprocess
import unittest
from unittest.mock import Mock, patch

import bluefield_ovs_offload_capture as capture
from test_bluefield_ovs_offload import FLOW, UFID, dump


class CaptureTests(unittest.TestCase):
    def setup_child(self):
        child = Mock(pid=9876)
        child.poll.return_value = None
        child.wait.side_effect = [subprocess.TimeoutExpired("traffic", 1), 0]
        return child

    def test_runs_existing_command_once_and_retains_replayable_samples(self):
        child = self.setup_child()
        command = ["existing-helper", "test"]
        with (
            patch.object(
                capture.subprocess, "Popen", return_value=child
            ) as start,
            patch.object(
                capture, "dump", side_effect=[dump(10, 1000), dump(20, 2300)]
            ),
        ):
            result = capture.capture(command, FLOW, 10)
        start.assert_called_once_with(command, start_new_session=True)
        self.assertEqual(
            result["deltas"], {UFID: {"packets": 10, "bytes": 1300}}
        )
        self.assertEqual(
            capture.growth(
                "\n".join(result["before"]), "\n".join(result["during"]), FLOW
            ),
            result["deltas"],
        )

    def test_snapshot_after_child_exit_does_not_count(self):
        child = self.setup_child()
        child.poll.side_effect = [None, None, None, 0]
        with (
            patch.object(capture.subprocess, "Popen", return_value=child),
            patch.object(
                capture, "dump", side_effect=[dump(10, 1000), dump(20, 2300)]
            ),
            self.assertRaisesRegex(ValueError, "without live"),
        ):
            capture.capture(["traffic"], FLOW, 10)

    def test_offload_evidence_does_not_override_failed_traffic(self):
        child = self.setup_child()
        child.wait.side_effect = [subprocess.TimeoutExpired("traffic", 1), 30]
        with (
            patch.object(capture.subprocess, "Popen", return_value=child),
            patch.object(
                capture, "dump", side_effect=[dump(10, 1000), dump(20, 2300)]
            ),
            self.assertRaises(subprocess.CalledProcessError) as error,
        ):
            capture.capture(["traffic"], FLOW, 10)
        self.assertEqual(error.exception.returncode, 30)

    def test_dump_timeout_cleans_up_traffic_process_group(self):
        child = self.setup_child()
        with (
            patch.object(capture.subprocess, "Popen", return_value=child),
            patch.object(
                capture,
                "dump",
                side_effect=subprocess.TimeoutExpired("ovs-appctl", 5),
            ),
            patch.object(capture.os, "killpg") as kill,
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            capture.capture(["traffic"], FLOW, 10)
        self.assertEqual(
            [call.args for call in kill.call_args_list],
            [(child.pid, signal.SIGTERM), (child.pid, signal.SIGKILL)],
        )

    def test_report_only_dump_failure_allows_traffic_to_complete(self):
        child = self.setup_child()
        child.wait.side_effect = [0]
        with (
            patch.object(capture.subprocess, "Popen", return_value=child),
            patch.object(
                capture, "dump", side_effect=FileNotFoundError("ovs-appctl")
            ),
            patch.object(capture, "stop") as stop,
        ):
            result = capture.capture(["traffic"], FLOW, 10, report_only=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("ovs-appctl", result["error"])
        child.wait.assert_called_once()
        stop.assert_not_called()
