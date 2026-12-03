#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Restore a recorded OVS endpoint path under its saved-state lock."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import bluefield_network_runtime as network
import bluefield_ovs_path as path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise ValueError("OVS restoration requires root")
        lock_fd = os.open(
            str(args.state) + ".lock",
            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(lock_fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fd = os.open(
                args.state, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            )
            with os.fdopen(fd) as stream:
                metadata = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_uid != 0
                    or metadata.st_mode & 0o077
                ):
                    raise ValueError(
                        "Require private root-owned regular state"
                    )
                state = json.load(stream)
            path.restore(state, lambda value: network.save(args.state, value))
            if (
                state.get("path_restoration", {}).get("restored") is not True
                or state.get("restored") is not True
                or state.get("status") != "restored"
            ):
                raise ValueError("Missing path restoration evidence")
        print("PASS: saved OVS path restoration verified")
        return 0
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as error:
        print("FAIL: " + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
