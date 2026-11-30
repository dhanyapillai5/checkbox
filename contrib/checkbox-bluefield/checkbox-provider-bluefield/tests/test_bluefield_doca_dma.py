# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only
"""Test the DMA helper without requiring DPU hardware."""

import contextlib
import importlib.util
import io
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "bin/bluefield_doca_dma.py"
SPEC = importlib.util.spec_from_file_location("bluefield_doca_dma", SCRIPT)
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)

SOURCE = """#include <string.h>
#include <stdio.h>
#define EXIT_SUCCESS 0
#define EXIT_FAILURE 1
#define DOCA_SUCCESS 0
#define DOCA_LOG_ERR(...) fprintf(stderr, __VA_ARGS__)
#define DOCA_LOG_INFO(...) printf(__VA_ARGS__)
int dma_local_copy(void *c, char *dst, char *src, size_t n) {
    (void)c;
    if (getchar() == 'p') memcpy(dst, src, n);
    return DOCA_SUCCESS;
}
int main(void) {
    int dma_conf = 0, result, exit_status = EXIT_FAILURE;
    char src_buffer[] = "payload", dst_buffer[sizeof(src_buffer)] = {0};
    size_t length = sizeof(src_buffer);
    result = dma_local_copy(&dma_conf, dst_buffer, src_buffer, length);
    if (result != DOCA_SUCCESS) goto src_buffer_cleanup;
\texit_status = EXIT_SUCCESS;
src_buffer_cleanup:
    return exit_status;
}
"""


class DmaTests(unittest.TestCase):
    def test_legacy_multiline_dma_call_can_be_instrumented(self):
        source = SOURCE.replace(
            "dma_local_copy(&dma_conf, dst_buffer, src_buffer, length)",
            "dma_local_copy(dma_conf.pci_address,\n"
            " dst_buffer, src_buffer, length)",
        )
        patched = helper.instrument(source)
        self.assertLess(
            patched.index("result = dma_local_copy"),
            patched.index(helper.MARKER),
        )
        self.assertLess(
            patched.index(helper.MARKER), patched.index(helper.ANCHOR)
        )

    def test_rejects_unrecognized_or_ambiguous_sample(self):
        for source in (
            "",
            SOURCE.replace(helper.ANCHOR, "exit_status = 0;"),
            SOURCE + helper.ANCHOR,
            SOURCE + helper.MARKER,
        ):
            with self.subTest(source=source), self.assertRaises(ValueError):
                helper.instrument(source)

    @unittest.skipUnless(
        shutil.which("cc"), "C compiler needed for comparison test"
    )
    def test_injected_comparison_rejects_mismatched_copied_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "sample.c"
            binary = Path(directory) / "sample"
            source.write_text(helper.instrument(SOURCE))
            subprocess.run(["cc", str(source), "-o", str(binary)], check=True)
            passed = subprocess.run(
                [str(binary)], input="p", text=True, capture_output=True
            )
            failed = subprocess.run(
                [str(binary)], input="x", text=True, capture_output=True
            )
            self.assertEqual(passed.returncode, 0)
            self.assertIn(helper.MARKER, passed.stdout)
            self.assertNotEqual(failed.returncode, 0)
            self.assertNotIn(helper.MARKER, failed.stdout)

    def test_invalid_address_is_rejected_before_commands(self):
        for address in ("", "03:00.0", "0000:03:00.8", "0000:03:00.0;id"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                helper.check(address)

    def run_check(self, output, exit_status=0):
        with tempfile.TemporaryDirectory() as directory:
            sample = Path(directory) / "doca_dma/dma_local_copy"
            sample.mkdir(parents=True)
            (sample / "dma_local_copy_main.c").write_text(SOURCE)

            def run(args, **kwargs):
                if args[0] == "pkg-config":
                    return subprocess.CompletedProcess(
                        args, 0, "-ldoca_dma\n", ""
                    )
                if args[0] == "cc":
                    self.assertIn("-ldoca_dma", args)
                    return subprocess.CompletedProcess(args, 0, "", "")
                self.assertEqual(
                    args[1:], ["-p", "0000:03:00.0", "-t", helper.PAYLOAD]
                )
                self.assertEqual(kwargs["timeout"], 30)
                return subprocess.CompletedProcess(
                    args, exit_status, output, ""
                )

            with patch.object(helper.subprocess, "run", side_effect=run):
                with contextlib.redirect_stdout(io.StringIO()):
                    helper.check("0000:03:00.0", Path(directory))

    def test_requires_byte_comparison_and_success_in_addition_to_exit_zero(
        self,
    ):
        good = helper.MARKER + "\nSample finished successfully\n"
        self.run_check(good)
        for output, status in (
            ("Sample finished successfully", 0),
            (helper.MARKER, 0),
            (good, 1),
        ):
            with self.subTest(output=output, status=status), self.assertRaises(
                ValueError
            ):
                self.run_check(output, status)

    def test_command_timeout_is_not_treated_as_success(self):
        with patch.object(
            helper.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("cc", 120),
        ):
            with self.assertRaises(subprocess.TimeoutExpired):
                helper.command(["cc"], cwd="/", timeout=120)


if __name__ == "__main__":
    unittest.main()
