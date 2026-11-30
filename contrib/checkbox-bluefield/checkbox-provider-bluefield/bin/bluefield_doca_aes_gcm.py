#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Build DOCA AES-GCM samples and verify a local encrypt/decrypt round trip."""

import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

SAMPLES = Path("/opt/mellanox/doca/samples/doca_aes_gcm")
PAYLOAD = b"BlueField AES-GCM test payload\n"
KEY = "000102030405060708090a0b0c0d0e0f"  # Public test vector only.
IV = "000102030405060708090a0b"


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


def check(address, samples=SAMPLES):
    if not re.fullmatch(
        r"[0-9a-f]{4}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]", address
    ):
        raise ValueError("Supply a full lowercase PCI address")
    with tempfile.TemporaryDirectory(prefix="bluefield-aes-gcm-") as temporary:
        work = Path(temporary)
        sdk = command(
            [
                "pkg-config",
                "--cflags",
                "--libs",
                "doca-common",
                "doca-aes-gcm",
                "doca-argp",
            ],
            cwd=samples,
            timeout=30,
        ).stdout
        for mode in ("encrypt", "decrypt"):
            source = samples / ("aes_gcm_" + mode)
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
                    "aes_gcm_{}_sample.c".format(mode),
                    "aes_gcm_{}_main.c".format(mode),
                    "../aes_gcm_common.c",
                    "../../common.c",
                    "../../../applications/common/utils.c",
                    *shlex.split(sdk),
                    "-o",
                    str(work / mode),
                ],
                cwd=source,
                timeout=120,
            )
        plain, cipher, restored = (
            work / name for name in ("plain", "cipher", "restored")
        )
        plain.write_bytes(PAYLOAD)
        for mode, source, target in (
            ("encrypt", plain, cipher),
            ("decrypt", cipher, restored),
        ):
            result = command(
                [
                    str(work / mode),
                    "-p",
                    address,
                    "-f",
                    str(source),
                    "-o",
                    str(target),
                    "-k",
                    KEY,
                    "-i",
                    IV,
                    "-t",
                    "16",
                ],
                cwd=work,
                timeout=30,
            )
            if (
                "Sample finished successfully"
                not in result.stdout + result.stderr
            ):
                raise ValueError("AES-GCM sample did not report success")
            if mode == "encrypt" and (
                not cipher.is_file()
                or len(cipher.read_bytes()) != len(PAYLOAD) + 16
                or cipher.read_bytes()[: len(PAYLOAD)] == PAYLOAD
            ):
                raise ValueError(
                    "AES-GCM ciphertext or authentication tag is invalid"
                )
        if restored.read_bytes() != PAYLOAD:
            raise ValueError("AES-GCM decrypted bytes differ from the input")
    print("PASS: DOCA AES-GCM encrypted and restored the known payload")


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
