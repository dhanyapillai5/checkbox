#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Run a bounded, byte-verified DOCA DMA local copy on an explicit DPU."""

import hashlib
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

SAMPLES = Path("/opt/mellanox/doca/samples")
PAYLOAD = "BlueField F02 DMA copy"
MARKER = "BLUEFIELD_DMA_BYTES_MATCH"
ANCHOR = "\texit_status = EXIT_SUCCESS;"
ASSERTION = (
    "\tif (memcmp(src_buffer, dst_buffer, length) != 0) {\n"
    '\t\tDOCA_LOG_ERR("BlueField DMA copied bytes differ");\n'
    "\t\tgoto src_buffer_cleanup;\n"
    "\t}\n"
    '\tDOCA_LOG_INFO("' + MARKER + '");\n'
)


def instrument(source):
    """Insert a comparison before success, or reject unknown sample layouts."""
    calls = list(re.finditer(r"\bresult\s*=\s*dma_local_copy\s*\(", source))
    if (
        source.count(ANCHOR) != 1
        or len(calls) != 1
        or source.count("src_buffer_cleanup:") != 1
        or MARKER in source
        or "#include <string.h>" not in source
    ):
        raise ValueError("Unsupported NVIDIA DMA sample source layout")
    if (
        not calls[0].start()
        < source.index(ANCHOR)
        < source.index("src_buffer_cleanup:")
    ):
        raise ValueError("Unexpected DMA sample success and cleanup order")
    return source.replace(ANCHOR, ASSERTION + ANCHOR)


def command(args, *, cwd, timeout):
    print("Command: {}".format(shlex.join(map(str, args))), flush=True)
    result = subprocess.run(
        args,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=dict(os.environ, LC_ALL="C"),
    )
    if result.stdout:
        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
    if result.stderr:
        print(
            result.stderr,
            end="" if result.stderr.endswith("\n") else "\n",
            file=sys.stderr,
        )
    if result.returncode:
        raise ValueError(
            "Command failed with exit {}".format(result.returncode)
        )
    return result


def check(address, samples=SAMPLES):
    if not re.fullmatch(
        r"[0-9a-f]{4}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]", address
    ):
        raise ValueError("Supply a full lowercase PCI address")
    source_dir = samples / "doca_dma/dma_local_copy"
    main = source_dir / "dma_local_copy_main.c"
    source = main.read_text()
    modified = instrument(source)
    print(
        "NVIDIA sample main SHA256: "
        + hashlib.sha256(source.encode()).hexdigest()
    )
    print("DMA PCI address: " + address)
    with tempfile.TemporaryDirectory(prefix="bluefield-dma-") as temporary:
        work = Path(temporary)
        patched_main = work / "dma_local_copy_main.c"
        patched_main.write_text(modified)
        sdk = command(
            [
                "pkg-config",
                "--cflags",
                "--libs",
                "doca-common",
                "doca-dma",
                "doca-argp",
            ],
            cwd=source_dir,
            timeout=30,
        ).stdout
        binary = work / "dma-local-copy"
        command(
            [
                "cc",
                "-I..",
                "-I../..",
                "-I../../..",
                "-I../../../applications/common",
                "-DDOCA_ALLOW_EXPERIMENTAL_API",
                "-DDOCA_ALLOW_DEPRECATED_API",
                "-Wno-missing-braces",
                "dma_local_copy_sample.c",
                str(patched_main),
                "../dma_common.c",
                "../../common.c",
                *shlex.split(sdk),
                "-o",
                str(binary),
            ],
            cwd=source_dir,
            timeout=120,
        )
        result = command(
            [str(binary), "-p", address, "-t", PAYLOAD],
            cwd=work,
            timeout=30,
        )
        output = result.stdout + "\n" + result.stderr
        if (
            MARKER not in output
            or "Sample finished successfully" not in output
        ):
            raise ValueError(
                "Missing DMA byte comparison or sample success evidence"
            )
    print("PASS: DOCA DMA copied the known payload byte-for-byte")


def main():
    try:
        check(os.environ.get("BLUEFIELD_DOCA_DMA_PCI", ""))
        return 0
    except (
        OSError,
        UnicodeError,
        ValueError,
        subprocess.TimeoutExpired,
    ) as exc:
        print("FAIL: {}".format(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
