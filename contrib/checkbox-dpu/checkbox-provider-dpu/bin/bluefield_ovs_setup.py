#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Capture and configure a saved OVS endpoint for subsequent traffic jobs."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import bluefield_network_runtime as network
import bluefield_ovs_endpoint as endpoint
import bluefield_ovs_path as path
import bluefield_ovs_runtime as runtime


def run(config_path, endpoint_path, state_path):
    if state_path.exists() or state_path.is_symlink():
        raise ValueError(
            "State path exists; inspect or restore before retrying"
        )
    config = runtime.validate(json.loads(config_path.read_text()))
    settings = json.loads(endpoint_path.read_text())
    state = runtime.capture(config)
    endpoint.validate(settings, state)
    fd = os.open(state_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(state, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    # Sync the directory as well: capture must survive before any changes.
    network.save(state_path, state)
    path.setup(state, settings, lambda value: network.save(state_path, value))
    if state.get("path_setup", {}).get("status") != "ready":
        raise ValueError("Missing ready OVS path evidence")
    print("PASS: saved OVS endpoint ready; explicit restoration required")
    print("State evidence: " + str(state_path))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--endpoint", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args(argv)

    def interrupted(signum, frame):
        raise InterruptedError(
            "OVS setup interrupted by signal " + str(signum)
        )

    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        if os.geteuid() != 0:
            raise ValueError("OVS endpoint setup requires root")
        fd = os.open(
            str(args.state) + ".lock",
            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            run(args.config, args.endpoint, args.state)
        return 0
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as error:
        print("FAIL: " + str(error), file=sys.stderr)
        print("State evidence: " + str(args.state), file=sys.stderr)
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    sys.exit(main())
