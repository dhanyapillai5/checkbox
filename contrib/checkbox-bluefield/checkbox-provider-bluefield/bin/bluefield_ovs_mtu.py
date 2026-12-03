#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Full-MTU IPv4 probe through an owned, ready OVS endpoint.

The caller holds the saved-state lock for the duration of the probe.
"""

import ipaddress
import os
from pathlib import Path
import re
import subprocess

import bluefield_network_trial as trial
import bluefield_ovs_endpoint as endpoint


def probe(
    state,
    query=trial.collect,
    execute=subprocess.run,
    net=Path("/sys/class/net"),
):
    journal = state["endpoint"]
    config = endpoint.validate(journal["config"], state)
    if (
        state["status"] != "ready"
        or state.get("restored") is not False
        or journal["status"] != "ready"
        or journal.get("restored") is not False
    ):
        raise ValueError("Require a ready, unrestored OVS endpoint")
    link, addresses = endpoint.observe(state, net, query)
    local = ipaddress.IPv4Interface(config["address"])
    name = state["config"]["bridge"]
    if (
        link["ifindex"] != journal["ifindex"]
        or link["mtu"] != config["mtu"]
        or "UP" not in link["flags"]
        or len(addresses) != 1
        or addresses[0].get("family") != "inet"
        or addresses[0].get("local") != str(local.ip)
        or addresses[0].get("prefixlen") != local.network.prefixlen
    ):
        raise ValueError("OVS endpoint identity, address or MTU differs")
    route = query("-j", "-4", "route", "get", config["peer_ip"])
    expected = {
        "dst": config["peer_ip"],
        "dev": name,
        "prefsrc": str(local.ip),
    }
    if (
        len(route) != 1
        or "gateway" in route[0]
        or route[0].get("type", "unicast") != "unicast"
        or any(route[0].get(key) != value for key, value in expected.items())
    ):
        raise ValueError("Peer route does not use direct OVS endpoint")
    payload = config["mtu"] - 28
    result = execute(
        [
            "ping",
            "-4",
            "-n",
            "-I",
            name,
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
            config["peer_ip"],
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
        env=dict(os.environ, LC_ALL="C"),
    )
    summaries = re.findall(
        r"(\d+) packets transmitted, (\d+) received, "
        r"(?:\+\d+ errors, )?([\d.]+)% packet loss",
        result.stdout,
    )
    if (
        result.returncode != 0
        or len(summaries) != 1
        or summaries[0] not in (("5", "5", "0"), ("5", "5", "0.0"))
    ):
        raise ValueError(
            "OVS full-MTU probe requires five replies without loss"
        )
    return {
        "status": "passed",
        "boot_id": state["boot_id"],
        "interface": name,
        "target": config["peer_ip"],
        "mtu": config["mtu"],
        "payload_bytes": payload,
        "transmitted": 5,
        "received": 5,
        "route": expected,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }
