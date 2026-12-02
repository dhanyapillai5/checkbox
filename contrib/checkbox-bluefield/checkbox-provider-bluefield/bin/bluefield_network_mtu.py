#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Verify full-MTU IPv4 delivery over a captured runtime bond/VLAN."""

import argparse
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import bluefield_network_runtime as runtime


def probe(
    state,
    target,
    query=runtime.trial.collect,
    execute=subprocess.run,
    net=Path("/sys/class/net"),
):
    config = runtime.identity(state, net)
    if state["status"] != "ready" or state.get("restored") is not False:
        raise ValueError("Require an active ready runtime state")
    address = ipaddress.IPv4Interface(config["address"])
    peer = ipaddress.IPv4Address(target)
    if (
        peer not in address.network
        or peer == address.ip
        or peer.is_multicast
        or peer.is_unspecified
        or address.network.prefixlen < 31
        and peer
        in (address.network.network_address, address.network.broadcast_address)
    ):
        raise ValueError(
            "Require a distinct usable peer in the runtime subnet"
        )
    links = runtime.owned_links(state, query)
    names = [config["bond_interface"], config["vlan_interface"]]
    names += [member["name"] for member in config["members"]]
    for name in names:
        row = links.get(name, {})
        if row.get("mtu") != config["mtu"] or "UP" not in row.get("flags", []):
            raise ValueError("Runtime link MTU/admin state differs: " + name)
    bond = config["bond_interface"]
    if any(links[m["name"]].get("master") != bond for m in config["members"]):
        raise ValueError("Runtime bond membership differs")
    route = query("-j", "-4", "route", "get", str(peer))
    expected = {
        "dst": str(peer),
        "dev": config["vlan_interface"],
        "prefsrc": str(address.ip),
    }
    if (
        len(route) != 1
        or route[0].get("type", "unicast") != "unicast"
        or "gateway" in route[0]
        or any(route[0].get(k) != v for k, v in expected.items())
    ):
        raise ValueError(
            "Peer route does not use the runtime VLAN and source IP"
        )
    payload = config["mtu"] - 28  # IPv4 header plus ICMP echo header.
    result = execute(
        [
            "ping",
            "-4",
            "-n",
            "-I",
            config["vlan_interface"],
            "-M",
            "do",
            "-s",
            str(payload),
            "-c",
            "5",
            "-W",
            "2",
            "-w",
            "15",
            str(peer),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        env=dict(os.environ, LC_ALL="C"),
        check=False,
    )
    print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    summary = re.findall(
        r"(\d+) packets transmitted, (\d+) received, "
        r"(?:\+\d+ errors, )?([\d.]+)% packet loss",
        result.stdout,
    )
    if (
        result.returncode != 0
        or len(summary) != 1
        or summary[0] != ("5", "5", "0")
        and summary[0] != ("5", "5", "0.0")
    ):
        raise ValueError(
            "Full-MTU probe requires all five replies without loss"
        )
    return {
        "status": "passed",
        "boot_id": state["boot_id"],
        "interface": config["vlan_interface"],
        "target": str(peer),
        "mtu": config["mtu"],
        "payload_bytes": payload,
        "transmitted": 5,
        "received": 5,
        "route": expected,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--target", required=True)
    args = parser.parse_args()
    try:
        if os.geteuid() != 0 or args.state.is_symlink():
            raise ValueError(
                "Require root and a private root-owned state file"
            )
        metadata = args.state.stat()
        if metadata.st_uid != 0 or metadata.st_mode & 0o077:
            raise ValueError("Require a private root-owned state file")
        fd = os.open(
            str(args.state) + ".lock",
            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = probe(json.loads(args.state.read_text()), args.target)
        print("MTU evidence: " + json.dumps(result, sort_keys=True))
        return 0
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        subprocess.SubprocessError,
    ) as error:
        print("FAIL: " + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
