#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Run a network round trip and retain restoration evidence for Checkbox."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys

import bluefield_network_runtime as runtime
import bluefield_network_trial as trial


def run(
    config_path,
    state_path,
    capture=trial.capture,
    setup=runtime.setup,
    restore=runtime.restore,
):
    if state_path.exists() or state_path.is_symlink():
        raise ValueError(
            "State path exists; inspect or restore before retrying"
        )
    config = trial.validate(json.loads(config_path.read_text()))
    state = capture(config)
    fd = os.open(state_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(state, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())

    def persist(value):
        runtime.save(state_path, value)

    try:
        setup(state, config["token"], persist)
        if state["status"] != "ready":
            raise ValueError("Runtime setup did not produce ready evidence")
    finally:
        if "runtime" in state:
            restore(state, config["token"], persist)
    if state.get("restored") is not True or state["status"] != "restored":
        raise ValueError("Missing successful restoration evidence")
    print("PASS: temporary bond/VLAN configuration and restoration verified")
    print("State evidence: " + str(state_path))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    try:
        if os.geteuid() != 0:
            raise ValueError("Runtime networking requires root")
        lock = os.open(
            str(args.state) + ".lock",
            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(lock, "w") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            run(args.config, args.state)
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


if __name__ == "__main__":
    sys.exit(main())
