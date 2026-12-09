#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Measure active-backup recovery under continuous IPv4 echo traffic."""

import argparse
import fcntl
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import bluefield_network_mtu as mtu
import bluefield_network_runtime as runtime
from bluefield_network_traffic import Traffic


def failover(
    state,
    target,
    maximum,
    persist,
    net=Path("/sys/class/net"),
    query=runtime.trial.collect,
    mutate=runtime.change,
    traffic_factory=Traffic,
    clock=time.monotonic,
    backend=None,
):
    if (
        type(maximum) not in (int, float)
        or not math.isfinite(maximum)
        or not (0.1 <= maximum <= 30)
    ):
        raise ValueError("Supply a recovery limit between 0.1 and 30 seconds")

    # Reuse identity, topology, route and full-MTU preflight before any change.
    def probe():
        if backend is None:
            mtu.probe(state, target, query=query, net=net)
        else:
            backend.probe()

    probe()
    config = state["config"]
    names = {m["name"] for m in config["members"]}
    bond = config.get("bond_interface", config.get("bond"))

    def active():
        if backend is not None:
            return backend.active()
        links = runtime.owned_links(state, query)
        row = links[bond]["linkinfo"]["info_data"]
        member = row.get("active_slave")
        if member not in names:
            raise ValueError("Bond has no recognised active physical member")
        return member, links

    original, _ = active()
    if original not in names:
        raise ValueError("Bond has no recognised active physical member")
    backup = next(name for name in names if name != original)
    traffic = traffic_factory(
        (
            config
            if backend is None
            else dict(
                config,
                vlan_interface=config["bridge"],
                mtu=state["endpoint"]["config"]["mtu"],
            )
        ),
        target,
    )
    changed = False
    record = {
        "status": "starting",
        "member": original,
        "backup": backup,
        "member_restored": False,
    }
    state["failover"] = record
    try:
        persist(state)
        deadline = clock() + 5
        baseline = set()
        while clock() < deadline and len(baseline) < 3:
            baseline.update(traffic.replies())
        if len(baseline) < 3:
            raise ValueError(
                "Continuous traffic baseline requires three replies"
            )
        if active()[0] != original:
            raise ValueError("Active member changed before fault injection")
        # Drain queued replies; require sequences beyond an in-flight guard.
        baseline.update(traffic.replies())
        cutoff = max(baseline) + 2
        record.update(status="member-down", sequence_cutoff=cutoff)
        persist(state)
        changed = True  # A timed-out ip command may still have taken effect.
        started = clock()
        mutate("link", "set", "dev", original, "down")
        deadline = started + maximum
        consecutive = []
        while clock() < deadline:
            replies = traffic.replies()
            current, links = active()
            if current != backup or "UP" in links[original]["flags"]:
                consecutive = []
                continue
            for sequence in replies:
                if sequence <= cutoff:
                    continue
                if consecutive and sequence != consecutive[-1] + 1:
                    consecutive = []
                consecutive.append(sequence)
            if len(consecutive) >= 3:
                recovered = clock() - started
                if recovered > maximum:
                    break
                record.update(
                    status="recovered",
                    recovery_seconds=recovered,
                    reply_sequences=consecutive[-3:],
                )
                break
        else:
            recovered = None
        if record["status"] != "recovered":
            raise ValueError("Traffic did not recover on backup within limit")
    except BaseException as error:
        record.update(status="failed", error=str(error))
        raise
    finally:
        try:
            if changed:
                if backend is not None:
                    backend.restore_member(original)
                else:
                    runtime.identity(state, net)
                    links = runtime.owned_links(state, query)
                    if links[original].get("master") != bond:
                        raise ValueError("Faulted member attachment changed")
                    mutate("link", "set", "dev", original, "up")
                    links = runtime.owned_links(state, query)
                    if "UP" not in links[original]["flags"]:
                        raise ValueError(
                            "Faulted member admin state not restored"
                        )
                record["member_restored"] = True
        except BaseException as error:
            record.update(status="failed", restore_error=str(error))
            raise
        finally:
            try:
                traffic.close()
            finally:
                persist(state)
    # Require usable full-MTU delivery again after returning the member.
    try:
        probe()
    except BaseException as error:
        record.update(status="failed", error=str(error))
        persist(state)
        raise
    record["status"] = "passed"
    persist(state)
    return {
        "status": "passed",
        "boot_id": state["boot_id"],
        "interface": (
            runtime.trial.interface(config)
            if backend is None
            else config["bridge"]
        ),
        "target": target,
        "faulted_member": original,
        "backup_member": backup,
        "maximum_seconds": maximum,
        "recovery_seconds": record["recovery_seconds"],
        "reply_sequences": record["reply_sequences"],
        "member_restored": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--maximum-seconds", type=float, required=True)
    args = parser.parse_args()

    def interrupted(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    try:
        metadata = args.state.stat()
        if (
            os.geteuid() != 0
            or args.state.is_symlink()
            or not args.state.is_file()
            or metadata.st_uid != 0
            or metadata.st_mode & 0o077
        ):
            raise ValueError(
                "Require root and a private root-owned state file"
            )
        fd = os.open(
            str(args.state) + ".lock",
            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            state = json.loads(args.state.read_text())
            result = failover(
                state,
                args.target,
                args.maximum_seconds,
                lambda value: runtime.save(args.state, value),
            )
        print("Failover evidence: " + json.dumps(result, sort_keys=True))
        return 0
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
        KeyboardInterrupt,
    ) as error:
        print("FAIL: " + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
