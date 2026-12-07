#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Fail if systemd lists failed units; never change service state."""

import os
import subprocess
import sys

LIST = [
    "systemctl",
    "list-units",
    "--system",
    "--state=failed",
    "--plain",
    "--no-legend",
    "--no-pager",
    "--no-ask-password",
]
ENV = dict(os.environ, LC_ALL="C")


def failed_units():
    result = subprocess.run(
        LIST, capture_output=True, text=True, timeout=30, env=ENV
    )
    if result.returncode:
        raise ValueError(
            "Unable to list failed units: " + result.stderr.strip()
        )
    return [line.split()[0] for line in result.stdout.splitlines() if line]


def show_journal(unit):
    """Print recent current-boot logs; diagnostics never decide outcome."""
    try:
        result = subprocess.run(
            ["journalctl", "-b", "-u", unit, "-n", "50", "--no-pager"],
            capture_output=True,
            text=True,
            timeout=30,
            env=ENV,
        )
        print(result.stdout.rstrip())
        if result.returncode:
            print("Journal unavailable: " + result.stderr.strip())
    except (OSError, subprocess.TimeoutExpired) as exc:
        print("Journal unavailable: {}".format(exc))


def main():
    try:
        units = failed_units()
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print("FAIL: {}".format(exc), file=sys.stderr)
        return 1
    if not units:
        print("PASS: no failed systemd units")
        return 0
    print("FAIL: failed systemd units: " + " ".join(units))
    for unit in units:
        print("\nRecent current-boot logs for {}:".format(unit))
        show_journal(unit)
    return 1


if __name__ == "__main__":
    sys.exit(main())
