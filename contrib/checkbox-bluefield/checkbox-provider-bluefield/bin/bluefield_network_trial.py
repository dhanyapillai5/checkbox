#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Validate runtime bond inputs and capture original state.

Include vlan_id and vlan_interface together for a tagged trial. Omit both
for an untagged bond; its test address is assigned directly to the bond.
"""

import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys

from bluefield_management import discover_interfaces


def validate(config):
    fields = {
        "hostname",
        "members",
        "primary",
        "bond_interface",
        "vlan_interface",
        "vlan_id",
        "mtu",
        "address",
        "management_peer_ip",
    }
    if isinstance(config, dict) and "vlan_id" not in config:
        fields -= {"vlan_id", "vlan_interface"}
    if not isinstance(config, dict) or set(config) != fields:
        raise ValueError(
            "Supply exactly the runtime network configuration fields"
        )
    if not isinstance(config["hostname"], str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9-]*", config["hostname"]
    ):
        raise ValueError("Invalid expected hostname")
    members = config["members"]
    if not isinstance(members, list) or len(members) != 2:
        raise ValueError("Supply exactly two physical bond members")
    names, macs, pcis = [], set(), set()
    for member in members:
        if not isinstance(member, dict) or set(member) != {
            "name",
            "mac",
            "pci",
        }:
            raise ValueError("Supply member name, MAC and PCI identity")
        if not isinstance(member["mac"], str) or not re.fullmatch(
            r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", member["mac"]
        ):
            raise ValueError("Invalid lowercase member MAC")
        if not isinstance(member["pci"], str) or not re.fullmatch(
            r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", member["pci"]
        ):
            raise ValueError("Invalid member PCI address")
        names.append(member["name"])
        macs.add(member["mac"])
        pcis.add(member["pci"])
    if len(macs) != 2 or len(pcis) != 2 or config["primary"] not in names:
        raise ValueError("Require distinct members and a selected primary")
    names += [config["bond_interface"]]
    if "vlan_id" in config:
        names.append(config["vlan_interface"])
    if any(
        not isinstance(name, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}", name)
        for name in names
    ) or len(set(names)) != len(names):
        raise ValueError("Require distinct valid interface names")
    for key, lower, upper in (("vlan_id", 1, 4094), ("mtu", 1280, 9216)):
        if key == "vlan_id" and key not in config:
            continue
        if type(config[key]) is not int or not lower <= config[key] <= upper:
            raise ValueError("Invalid " + key)
    if not isinstance(config["address"], str) or "/" not in config["address"]:
        raise ValueError("Supply static IPv4 address/prefix")
    address = ipaddress.IPv4Interface(config["address"])
    management = ipaddress.IPv4Address(config["management_peer_ip"])
    for value in (address.ip, management):
        if any(
            (
                value.is_unspecified,
                value.is_multicast,
                value.is_loopback,
                value.is_link_local,
            )
        ):
            raise ValueError("Require usable unicast IPv4 addresses")
    if management in address.network or (
        address.network.prefixlen < 31
        and address.ip
        in (address.network.network_address, address.network.broadcast_address)
    ):
        raise ValueError("Test address is unusable or overlaps management")
    return config


def interface(config):
    """Return the L3 device for a tagged or untagged bond trial."""
    return config.get("vlan_interface") or config["bond_interface"]


def collect(*args):
    result = subprocess.run(
        ["ip", *args],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
        env=dict(os.environ, LC_ALL="C"),
    )
    rows = json.loads(result.stdout)
    if not isinstance(rows, list) or any(
        not isinstance(r, dict) for r in rows
    ):
        raise ValueError("Invalid ip observation JSON")
    return rows


def capture(config, net=Path("/sys/class/net"), query=collect):
    validate(config)
    if socket.gethostname().split(".", 1)[0] != config["hostname"]:
        raise ValueError("DPU hostname differs from supplied configuration")
    drivers = discover_interfaces(net)
    management = set()
    for driver in ("mlxbf_gige", "virtio_net"):
        matches = [
            name
            for name, identity in drivers.items()
            if identity["driver"] == driver
            and (
                driver != "virtio_net"
                or identity["parent_driver"] == "bf-tmfifo"
            )
        ]
        if len(matches) != 1:
            raise ValueError(
                "Require uniquely discovered OOB and tmfifo interfaces"
            )
        management.update(matches)
    links = query("-d", "-j", "link", "show")
    addresses = query("-j", "address", "show")
    route = query("-j", "-4", "route", "get", config["management_peer_ip"])
    if len(route) != 1 or route[0].get("dev") not in management:
        raise ValueError(
            "Management route is not independent of the test members"
        )
    members = {row["name"] for row in config["members"]}
    temporary = {config["bond_interface"], interface(config)}
    if (members | temporary) & management or temporary & {
        row.get("ifname") for row in links
    }:
        raise ValueError(
            "Test names collide with management or existing interfaces"
        )
    identities = {}
    for member in config["members"]:
        name = member["name"]
        matches = [row for row in links if row.get("ifname") == name]
        device = (net / name / "device").resolve(strict=True)
        if (
            len(matches) != 1
            or device.name != member["pci"]
            or drivers.get(name, {}).get("driver") != "mlx5_core"
        ):
            raise ValueError("Physical member PCI/driver mismatch: " + name)
        row = matches[0]
        observed = [r for r in addresses if r.get("ifname") == name]
        if (
            type(row.get("ifindex")) is not int
            or row["ifindex"] < 1
            or sum(r.get("ifindex") == row["ifindex"] for r in links) != 1
            or type(row.get("mtu")) is not int
            or not isinstance(row.get("flags"), list)
            or len(observed) != 1
            or observed[0].get("ifindex") != row["ifindex"]
            or not isinstance(observed[0].get("addr_info"), list)
        ):
            raise ValueError("Incomplete original member state: " + name)
        if (
            row.get("address", "").lower() != member["mac"]
            or row.get("master")
            or row.get("linkinfo")
            or (net / name / "master").exists()
            or list((net / name).glob("upper_*"))
        ):
            raise ValueError("Member is mismatched or already in use: " + name)
        if (net / name / "phys_port_name").read_text().strip() not in (
            "p0",
            "p1",
        ):
            raise ValueError(
                "Member is not a physical BlueField port: " + name
            )
        identities[name] = {
            "pci": device.name,
            "mac": row["address"],
            "ifindex": row["ifindex"],
        }
    test = ipaddress.IPv4Interface(config["address"]).network
    for row in addresses:
        for entry in row.get("addr_info", []):
            current = ipaddress.ip_interface(
                "{}/{}".format(entry["local"], entry["prefixlen"])
            )
            if current.version == 4 and test.overlaps(current.network):
                raise ValueError(
                    "Runtime subnet overlaps an existing interface"
                )
    return {
        "schema_version": 1,
        "status": "captured",
        "config": config,
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "kernel": os.uname().release,
        "identities": identities,
        "management_interfaces": sorted(management),
        "management_route": route,
        "links": links,
        "addresses": addresses,
        "routes": query("-j", "route", "show", "table", "all"),
        "rules": query("-j", "rule", "show"),
        "ipv6_routes": query("-j", "-6", "route", "show", "table", "all"),
        "ipv6_rules": query("-j", "-6", "rule", "show"),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.state.exists() or args.state.is_symlink():
            raise ValueError(
                "State path already exists; inspect before retrying"
            )
        state = capture(json.loads(args.config.read_text()))
        fd = os.open(args.state, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(state, stream, indent=2)
            stream.write("\n")
        print(
            "PASS: original network state captured; no configuration changed"
        )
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
