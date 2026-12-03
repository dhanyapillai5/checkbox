#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Run a physical DOCA OVS round trip and retain restoration evidence."""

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


def run(config_path, state_path, endpoint_path=None):
    if state_path.exists() or state_path.is_symlink():
        raise ValueError(
            "State path exists; inspect or restore before retrying"
        )
    config = runtime.validate(json.loads(config_path.read_text()))
    state = runtime.capture(config)
    settings = None
    if endpoint_path is not None:
        settings = endpoint.validate(
            json.loads(endpoint_path.read_text()), state
        )
    fd = os.open(state_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(state, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())

    def persist(value):
        network.save(state_path, value)

    persist(state)
    setup = runtime.setup if settings is None else path.setup
    restore = runtime.restore if settings is None else path.restore
    try:
        if settings is None:
            setup(state, persist)
        else:
            setup(state, settings, persist)
            if state.get("path_setup", {}).get("status") != "ready":
                raise ValueError("Missing ready OVS path evidence")
        if state["status"] != "ready":
            raise ValueError("OVS setup did not produce ready evidence")
    finally:
        if state["status"] not in ("captured", "restored"):
            restore(state, persist)
    if state.get("restored") is not True or state["status"] != "restored":
        raise ValueError("Missing successful OVS restoration evidence")
    print("PASS: physical DOCA port OVS setup and restoration verified")
    print("State evidence: " + str(state_path))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--endpoint", type=Path)
    args = parser.parse_args()

    def interrupted(signum, frame):
        raise InterruptedError(
            "OVS check interrupted by signal " + str(signum)
        )

    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        if os.geteuid() != 0:
            raise ValueError("OVS configuration requires root")
        lock = os.open(
            str(args.state) + ".lock",
            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(lock, "w") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            run(args.config, args.state, args.endpoint)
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
