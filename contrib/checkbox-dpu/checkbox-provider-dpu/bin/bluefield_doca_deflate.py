#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Verify DOCA DEFLATE decompression against a known zlib fixture."""

import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import zlib

SAMPLE = Path("/opt/mellanox/doca/samples/doca_compress/decompress_deflate")
PAYLOAD = b"BlueField DEFLATE test payload\n" * 32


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
            file=sys.stderr,
            end="" if result.stderr.endswith("\n") else "\n",
        )
    if result.returncode:
        raise ValueError(
            "Command failed with exit {}".format(result.returncode)
        )
    return result


def check(address, sample=SAMPLE):
    if not re.fullmatch(
        r"[0-9a-f]{4}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]", address
    ):
        raise ValueError("Supply a full lowercase PCI address")
    with tempfile.TemporaryDirectory(prefix="bluefield-deflate-") as temporary:
        work = Path(temporary)
        sdk = command(
            [
                "pkg-config",
                "--cflags",
                "--libs",
                "doca-common",
                "doca-compress",
                "doca-argp",
            ],
            cwd=sample,
            timeout=30,
        ).stdout
        binary = work / "decompress"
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
                "decompress_deflate_sample.c",
                "decompress_deflate_main.c",
                "../compress_common.c",
                "../../common.c",
                "../../../applications/common/utils.c",
                *shlex.split(sdk),
                "-o",
                str(binary),
            ],
            cwd=sample,
            timeout=120,
        )
        source = work / "compressed"
        output = work / "restored"
        source.write_bytes(zlib.compress(PAYLOAD))
        result = command(
            [
                str(binary),
                "-p",
                address,
                "-f",
                str(source),
                "-o",
                str(output),
                "--with-frame",
            ],
            cwd=work,
            timeout=30,
        )
        if "Sample finished successfully" not in result.stdout + result.stderr:
            raise ValueError("DEFLATE sample did not report success")
        if output.read_bytes() != PAYLOAD:
            raise ValueError(
                "DEFLATE decompressed bytes differ from the input"
            )
    print("PASS: DOCA DEFLATE decompressed the known payload")


def main():
    try:
        check(os.environ.get("BLUEFIELD_DOCA_PCI", ""))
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
