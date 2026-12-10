#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Measure OVS active-backup recovery with continuous full-MTU traffic."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import time

import bluefield_network_failover as recovery
import bluefield_network_runtime as network
import bluefield_ovs_mtu as mtu
import bluefield_ovs_runtime as runtime

# Polls (1 s apart) for the restored member to become active again: the bond
# updelay plus slack for OVS to notice the link.
SETTLE_POLLS = runtime.BOND_UPDELAY_MS // 1000 + 30


class Backend:
    def __init__(self, state, query, mutate, net, sleep=time.sleep):
        self.state, self.query, self.mutate, self.net = (
            state,
            query,
            mutate,
            net,
        )
        self.sleep = sleep
        self.restored = None

    def probe(self):
        # After restore, probe only once OVS has failed back to the member so
        # the check covers the restored path, not the backup.
        if self.restored is not None:
            for _ in range(SETTLE_POLLS):
                if self.active()[0] == self.restored:
                    break
                self.sleep(1)
            else:
                raise ValueError(
                    "Restored OVS member did not become active again"
                )
        mtu.probe(self.state, query=self.query, net=self.net)

    def active(self):
        runtime.guard(self.state, self.net, self.query)
        if not runtime.owned(self.state):
            raise ValueError("OVS bond ownership missing")
        config = self.state["config"]
        result = subprocess.run(
            ["ovs-appctl", "-t", "ovs-vswitchd", "bond/show", config["bond"]],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
            env=dict(os.environ, LC_ALL="C"),
        )
        if not re.search(
            r"^bond_mode:\s*active-backup\s*$", result.stdout, re.M
        ):
            raise ValueError("OVS bond is not active-backup")
        # OVS reports a per-member block followed by an indented active marker
        # ("slave" in older releases, "member" in current versions).
        active = re.findall(
            r"^(?:member|slave) (\S+): enabled\n"
            r"[ \t]+active (?:member|slave)[ \t]*$",
            result.stdout,
            re.M,
        )
        names = {m["name"] for m in config["members"]}
        if len(active) > 1 or (active and active[0] not in names):
            raise ValueError("Require one recognised OVS active member")
        links = {
            r["ifname"]: r for r in self.query("-d", "-j", "link", "show")
        }
        if not names <= links.keys():
            raise ValueError("OVS physical member missing")
        return active[0] if active else None, links

    def restore_member(self, name):
        # No usable active member is required to restore the faulted member.
        runtime.guard(self.state, self.net, self.query)
        if not runtime.owned(self.state):
            raise ValueError("OVS bond ownership missing during recovery")
        self.mutate("link", "set", "dev", name, "up")
        links = {
            r["ifname"]: r for r in self.query("-d", "-j", "link", "show")
        }
        if "UP" not in links[name]["flags"]:
            raise ValueError("OVS member admin state not restored")
        self.restored = name


def failover(
    state,
    maximum,
    persist,
    query=runtime.trial.collect,
    mutate=network.change,
    net=Path("/sys/class/net"),
    sleep=time.sleep,
    **kwargs
):
    if "bond" not in state["config"]:
        raise ValueError("OVS failover requires an OVS-managed bond")
    backend = Backend(state, query, mutate, net, sleep)
    return recovery.failover(
        state,
        state["endpoint"]["config"]["peer_ip"],
        maximum,
        persist,
        query=query,
        mutate=mutate,
        net=net,
        backend=backend,
        **kwargs,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--maximum-seconds", type=float, required=True)
    args = parser.parse_args(argv)

    def interrupted(_signum, _frame):
        raise InterruptedError("OVS failover terminated")

    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        if os.geteuid() != 0:
            raise ValueError("OVS failover requires root")
        fd = os.open(
            str(args.state) + ".lock",
            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(fd, "w") as lock:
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
            result = failover(
                state,
                args.maximum_seconds,
                lambda v: network.save(args.state, v),
            )
        print("OVS failover evidence: " + json.dumps(result, sort_keys=True))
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
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    sys.exit(main())
