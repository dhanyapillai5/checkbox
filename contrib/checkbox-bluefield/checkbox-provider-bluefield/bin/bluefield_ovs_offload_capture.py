#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Collect DOCA counter evidence during one existing traffic command."""

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from bluefield_ovs_offload import growth, matching


def retain(snapshot, deltas):
    prefixes = tuple(f"ufid:{uid}," for uid in deltas)
    lines = [
        line
        for line in snapshot.splitlines()
        if line.lstrip().lower().startswith(prefixes)
    ]
    if len(lines) != len(deltas):
        raise ValueError("Cannot retain matching offload snapshots")
    return lines


def dump(timeout):
    return subprocess.run(
        [
            "ovs-appctl",
            "-t",
            "ovs-vswitchd",
            "dpctl/dump-flows",
            "-m",
            "doca@ovs-doca",
            "type=offloaded",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=timeout,
        env=dict(os.environ, LC_ALL="C"),
    ).stdout


def stop(child):
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    # The wrapper's child can exit ahead of iperf3 descendants.
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    child.wait()


def capture(command, flow, seconds, *, report_only=False):
    if type(seconds) is not int or not 5 <= seconds <= 4 * 60 * 60:
        raise ValueError(
            "Require a traffic command budget of 5 to 14400 seconds"
        )
    if not command:
        raise ValueError("Supply the existing traffic command")
    matching("", flow)  # Validate inputs before starting the traffic command.
    deadline = time.monotonic() + seconds
    child = subprocess.Popen(command, start_new_session=True)
    completed = False
    try:
        first = None
        evidence = None
        while child.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Traffic command exceeded its budget")
            try:
                current = dump(min(5, remaining))
                has_match = matching(current, flow)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                if not report_only:
                    raise
                evidence = {
                    "flow": flow,
                    "status": "failed",
                    "error": str(error),
                }
                break
            # A dump that completes after iperf exits is not live evidence.
            if child.poll() is not None:
                break
            if has_match:
                if first is not None:
                    try:
                        deltas = growth(first, current, flow)
                    except ValueError:
                        # A reinstalled flow needs a new baseline.
                        pass
                    else:
                        evidence = {
                            "flow": flow,
                            "deltas": deltas,
                            "before": retain(first, deltas),
                            "during": retain(current, deltas),
                        }
                        if report_only:
                            evidence["status"] = "passed"
                        break
                first = current
            try:
                child.wait(timeout=min(1, max(0, deadline - time.monotonic())))
            except subprocess.TimeoutExpired:
                continue
            break
        status = child.wait(timeout=max(0, deadline - time.monotonic()))
        completed = True
        if status:
            raise subprocess.CalledProcessError(status, command)
        if report_only:
            if evidence is None:
                return {
                    "flow": flow,
                    "status": "failed",
                    "error": "No live DOCA counter growth",
                }
            return evidence
        if evidence is None:
            raise ValueError("Traffic ended without live DOCA counter growth")
        return evidence
    finally:
        if not completed:
            stop(child)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flow", type=Path, required=True)
    parser.add_argument("--timeout", type=int, required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()

    def interrupted(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    command = args.command
    if command and command[0] == "--":
        command = command[1:]
    evidence = capture(
        command, json.loads(args.flow.read_text()), args.timeout
    )
    print("DOCA offload evidence: " + json.dumps(evidence, sort_keys=True))


if __name__ == "__main__":
    main()
