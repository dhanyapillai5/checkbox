# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only
"""Exercise AES-GCM validation without requiring DPU hardware."""

import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "bin/bluefield_doca_aes_gcm.py"
SPEC = importlib.util.spec_from_file_location("bluefield_doca_aes_gcm", SCRIPT)
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


class AesGcmTests(unittest.TestCase):
    def test_bad_pci_is_rejected_before_running_commands(self):
        for address in ("", "03:00.0", "0000:03:00.8", "0000:03:00.0;id"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                helper.check(address)

    def check_fixture(self, *, cipher=None, restored=None, output=None):
        calls = []

        def run(args, *, cwd, timeout):
            calls.append(args)
            if args[0] == "pkg-config":
                return subprocess.CompletedProcess(
                    args, 0, "-ldoca_aes_gcm", ""
                )
            if args[0] == "cc":
                return subprocess.CompletedProcess(args, 0, "", "")
            self.assertEqual(args[args.index("-p") + 1], "0000:03:00.0")
            target = Path(args[args.index("-o") + 1])
            if Path(args[0]).name == "encrypt":
                target.write_bytes(
                    cipher
                    if cipher is not None
                    else b"x" * (len(helper.PAYLOAD) + 16)
                )
            else:
                target.write_bytes(
                    restored if restored is not None else helper.PAYLOAD
                )
            return subprocess.CompletedProcess(
                args,
                0,
                (
                    output
                    if output is not None
                    else "Sample finished successfully"
                ),
                "",
            )

        with tempfile.TemporaryDirectory() as samples:
            with patch.object(helper, "command", side_effect=run):
                helper.check("0000:03:00.0", Path(samples))
        return calls

    def test_roundtrip_uses_selected_device_and_compares_output(self):
        calls = self.check_fixture()
        self.assertEqual(
            [Path(c[0]).name for c in calls],
            ["pkg-config", "cc", "cc", "encrypt", "decrypt"],
        )

    def test_rejects_invalid_ciphertext_or_decrypted_data(self):
        for kwargs in (
            {"cipher": b""},
            {"cipher": helper.PAYLOAD + b"x" * 16},
            {"restored": b"wrong"},
            {"output": "task completed"},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.check_fixture(**kwargs)

    def test_command_failure_and_timeout_do_not_pass(self):
        with patch.object(
            helper.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 1, "", "error"),
        ):
            with self.assertRaises(ValueError):
                helper.command(["cc"], cwd="/", timeout=120)
        with patch.object(
            helper.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("cc", 120),
        ):
            with self.assertRaises(subprocess.TimeoutExpired):
                helper.command(["cc"], cwd="/", timeout=120)


if __name__ == "__main__":
    unittest.main()
