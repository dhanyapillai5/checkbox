# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only
"""Check partial reads, reply selection and bounded ping cleanup offline."""

from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_network_traffic as traffic


class TrafficTests(unittest.TestCase):
    def setUp(self):
        self.process = Mock()
        self.process.poll.return_value = None
        self.spawn = self.enterContext(
            patch.object(
                traffic.subprocess, "Popen", return_value=self.process
            )
        )
        self.selector = Mock()
        self.selector.select.return_value = [
            (SimpleNamespace(fileobj=self.process.stdout), None)
        ]
        self.enterContext(
            patch.object(
                traffic.selectors,
                "DefaultSelector",
                return_value=self.selector,
            )
        )
        self.read = self.enterContext(patch.object(traffic.os, "read"))
        self.client = traffic.Traffic(
            {"vlan_interface": "test-vlan"}, "192.0.2.2"
        )

    def test_partial_lines_wait_for_completion_and_ignore_non_replies(self):
        self.read.side_effect = [
            b"64 bytes from 192.0.2.2: icmp_seq=1 ttl=64 ti",
            b"me=0.1 ms\nno answer yet for icmp_seq=2\n"
            b"64 bytes from 192.0.2.2: icmp_seq=3 ttl=64 time=0.2 ms\n",
        ]
        self.assertEqual(self.client.replies(), [])
        self.assertEqual(self.client.replies(), [1, 3])
        args = self.spawn.call_args.args[0]
        self.assertIn("test-vlan", args)
        self.assertEqual(args[args.index("-i") + 1], "0.1")
        self.assertEqual(args[args.index("-w") + 1], "90")

    def test_duplicate_reply_is_not_returned(self):
        self.read.return_value = (
            b"64 bytes from 192.0.2.2: icmp_seq=2 ttl=64 time<1 ms (DUP!)\n"
        )
        self.assertEqual(self.client.replies(), [])

    def test_no_readable_output_returns_without_blocking(self):
        self.selector.select.return_value = []
        self.assertEqual(self.client.replies(), [])
        self.read.assert_not_called()
        self.selector.select.assert_called_once_with(timeout=0.05)

    def test_eof_and_early_process_exit_fail(self):
        self.read.return_value = b""
        with self.assertRaisesRegex(ValueError, "ended unexpectedly"):
            self.client.replies()
        self.selector.select.return_value = []
        self.process.poll.return_value = 1
        with self.assertRaisesRegex(ValueError, "stopped"):
            self.client.replies()

    def test_cleanup_escalates_after_bounded_wait(self):
        self.process.wait.side_effect = [
            subprocess.TimeoutExpired("ping", 3),
            0,
        ]
        self.client.close()
        self.process.terminate.assert_called_once()
        self.process.kill.assert_called_once()
        self.assertEqual(self.process.wait.call_count, 2)
        self.selector.close.assert_called_once()
        self.process.stdout.close.assert_called_once()

    def test_registration_failure_closes_started_process(self):
        self.selector.register.side_effect = OSError("selector failed")
        with self.assertRaises(OSError):
            traffic.Traffic({"vlan_interface": "test-vlan"}, "192.0.2.2")
        self.process.terminate.assert_called_once()
        self.selector.close.assert_called_once()
