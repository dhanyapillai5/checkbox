#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Set up and restore a captured, run-owned BlueField network trial."""

import argparse
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

import bluefield_network_trial as trial


def change(*args):
    subprocess.run(
        ["ip", *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
        env=dict(os.environ, LC_ALL="C"),
    )


def save(path, state):
    """Atomically retain intent before a potentially ambiguous change."""
    fd, name = tempfile.mkstemp(prefix=".network-trial-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(state, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def observation(query):
    return {
        "links": query("-d", "-j", "link", "show"),
        "addresses": query("-j", "address", "show"),
        "routes": query("-j", "route", "show", "table", "all"),
        "rules": query("-j", "rule", "show"),
        "ipv6_routes": query("-j", "-6", "route", "show", "table", "all"),
        "ipv6_rules": query("-j", "-6", "rule", "show"),
    }


def comparable(state):
    """Compare configuration, excluding counters and dynamic link readiness."""
    links = []
    for row in state["links"]:
        links.append(
            {
                key: row.get(key)
                for key in (
                    "ifname",
                    "ifindex",
                    "address",
                    "mtu",
                    "master",
                    "ifalias",
                    "linkinfo",
                    "link",
                    "link_index",
                )
            }
            | {"up": "UP" in row.get("flags", [])}
        )
    addresses = []
    for row in state["addresses"]:
        entries = [
            {
                k: v
                for k, v in entry.items()
                if k not in ("valid_life_time", "preferred_life_time")
            }
            for entry in row["addr_info"]
        ]
        addresses.append(
            {
                "ifname": row["ifname"],
                "addr_info": sorted(
                    entries,
                    key=lambda entry: json.dumps(entry, sort_keys=True),
                ),
            }
        )
    result = {"links": links, "addresses": addresses}
    for key in ("routes", "rules", "ipv6_routes", "ipv6_rules"):
        result[key] = [
            {k: v for k, v in row.items() if k not in ("cache", "expires")}
            for row in state[key]
        ]
    return {
        key: sorted(rows, key=lambda row: json.dumps(row, sort_keys=True))
        for key, rows in result.items()
    }


def identity(state, net):
    config = trial.validate(state["config"])
    if (
        state["schema_version"] != 1
        or state["boot_id"]
        != Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        or state["kernel"] != os.uname().release
        or config["hostname"] != socket.gethostname().split(".", 1)[0]
    ):
        raise ValueError("Boot, kernel or hostname identity changed")
    drivers = trial.discover_interfaces(net)
    for member in config["members"]:
        name = member["name"]
        if (
            (net / name / "device").resolve(strict=True).name != member["pci"]
            or drivers.get(name, {}).get("driver") != "mlx5_core"
            or (net / name / "phys_port_name").read_text().strip()
            not in ("p0", "p1")
        ):
            raise ValueError("Physical member identity changed: " + name)
    return config


def parent_index(row, links):
    """Return a stacked link's parent ifindex.

    iproute2 JSON reports a same-namespace parent by name ("link") and only
    uses "link_index" when the name cannot be resolved.
    """
    if row.get("link_index") is not None:
        return row["link_index"]
    return links.get(row.get("link"), {}).get("ifindex")


def owned_links(state, query):
    config = state["config"]
    rows = query("-d", "-j", "link", "show")
    links = {row["ifname"]: row for row in rows}
    if len(links) != len(rows):
        raise ValueError("Ambiguous interface observation")
    bond = config["bond_interface"]
    vlan = trial.interface(config)
    journal = state["runtime"]
    expected = ipaddress.IPv4Interface(config["address"])
    for row in query("-j", "address", "show"):
        if row["ifname"] not in (bond, vlan):
            continue
        for address in row["addr_info"]:
            if (
                row["ifname"] != vlan
                or address.get("local") != str(expected.ip)
                or address.get("prefixlen") != expected.network.prefixlen
            ):
                raise ValueError("Foreign address on temporary interface")
    members = {member["name"] for member in config["members"]}
    for row in rows:
        if row.get("master") in (bond, vlan) and row["ifname"] not in members:
            raise ValueError("Foreign attachment to temporary interface")
        parents = {
            links[name]["ifindex"]
            for name in (bond, vlan, *members)
            if name in links
        }
        if (
            parent_index(row, links) is not None
            and parent_index(row, links) in parents
            and row["ifname"] != vlan
        ):
            raise ValueError("Foreign upper interface on trial links")
    temporary = [(bond, "bond")]
    if "vlan_id" in config:
        temporary.append((vlan, "vlan"))
    for name, kind in temporary:
        row = links.get(name)
        if row is None:
            continue
        info = row.get("linkinfo", {})
        if (
            info.get("info_kind") != kind
            or name not in journal["created"]
            or row.get("master")
            or row["ifindex"] != journal["indices"].get(name)
        ):
            raise ValueError("Temporary interface ownership changed: " + name)
        if kind == "vlan" and (
            info.get("info_data", {}).get("id") != config["vlan_id"]
            or parent_index(row, links) != links.get(bond, {}).get("ifindex")
        ):
            raise ValueError("Temporary VLAN parent/tag changed")
        if kind == "bond" and info.get("info_data", {}).get("mode") != (
            "active-backup"
        ):
            raise ValueError("Temporary bond mode changed")
    for member in config["members"]:
        name = member["name"]
        row = links.get(name, {})
        if (
            row.get("ifindex") != state["identities"][name]["ifindex"]
            or row.get("master") not in (None, bond)
            or (row.get("master") == bond and bond not in links)
            or row.get("address")
            not in {
                member["mac"],
                next(
                    m["mac"]
                    for m in config["members"]
                    if m["name"] == config["primary"]
                ),
            }
        ):
            raise ValueError("Member identity or attachment changed: " + name)
    route = query("-j", "-4", "route", "get", config["management_peer_ip"])
    if (
        len(route) != 1
        or route[0].get("dev") not in state["management_interfaces"]
    ):
        raise ValueError("Independent management route lost")
    return links


def restore(
    state,
    persist,
    net=Path("/sys/class/net"),
    query=trial.collect,
    mutate=change,
):
    config = identity(state, net)
    if state["status"] not in (
        "setting-up",
        "ready",
        "setup-failed",
        "restoring",
        "restore-failed",
        "restored",
    ):
        raise ValueError("State does not authorise restoration")
    state["status"] = "restoring"
    state["restored"] = False
    persist(state)
    try:
        links = owned_links(state, query)
        for name in dict.fromkeys(
            (trial.interface(config), config["bond_interface"])
        ):
            if name in links:
                owned_links(state, query)
                mutate("link", "delete", "dev", name)
        for member in config["members"]:
            name = member["name"]
            if name not in state["runtime"]["touched"]:
                continue
            owned_links(state, query)
            original = next(r for r in state["links"] if r["ifname"] == name)
            mutate("link", "set", "dev", name, "down")
            mutate("link", "set", "dev", name, "address", original["address"])
            mutate("link", "set", "dev", name, "mtu", str(original["mtu"]))
            if "UP" in original["flags"]:
                mutate("link", "set", "dev", name, "up")
        state["restoration"] = observation(query)
        if comparable(state["restoration"]) != comparable(state):
            raise ValueError("Original network configuration not restored")
        state["status"] = "restored"
        state["restored"] = True
        persist(state)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as error:
        state["status"] = "restore-failed"
        state["restored"] = False
        state["restore_error"] = str(error)
        persist(state)
        raise


def setup(
    state,
    persist,
    net=Path("/sys/class/net"),
    query=trial.collect,
    mutate=change,
):
    config = identity(state, net)
    if state["status"] != "captured" or "runtime" in state:
        raise ValueError("Setup requires an unused captured state")
    current = trial.capture(config, net, query)
    if comparable(current) != comparable(state):
        raise ValueError("Network configuration changed since capture")
    for member in config["members"]:
        name = member["name"]
        address = next(r for r in current["addresses"] if r["ifname"] == name)
        if (
            address["addr_info"]
            or Path("/proc/sys/net/ipv6/conf", name, "disable_ipv6")
            .read_text()
            .strip()
            != "1"
        ):
            raise ValueError(
                "Require address-free, IPv6-disabled test members"
            )
    state["runtime"] = {"created": [], "indices": {}, "touched": []}
    state["status"] = "setting-up"
    state["restored"] = False
    persist(state)

    def create(name, kind, *args):
        state["runtime"]["created"].append(name)
        persist(state)
        try:
            mutate(*args)
        finally:
            rows = query("-d", "-j", "link", "show")
            matches = [row for row in rows if row["ifname"] == name]
            if (
                len(matches) == 1
                and matches[0].get("linkinfo", {}).get("info_kind") == kind
            ):
                state["runtime"]["indices"][name] = matches[0]["ifindex"]
                persist(state)

    try:
        bond, vlan = config["bond_interface"], trial.interface(config)
        create(
            bond,
            "bond",
            "link",
            "add",
            "name",
            bond,
            "type",
            "bond",
            "mode",
            "active-backup",
            "miimon",
            "100",
        )
        owned_links(state, query)
        mutate("link", "set", "dev", bond, "addrgenmode", "none")
        mutate(
            "link",
            "set",
            "dev",
            bond,
            "address",
            next(
                m["mac"]
                for m in config["members"]
                if m["name"] == config["primary"]
            ),
        )
        for member in config["members"]:
            name = member["name"]
            owned_links(state, query)
            state["runtime"]["touched"].append(name)
            persist(state)
            mutate("link", "set", "dev", name, "down")
            mutate("link", "set", "dev", name, "master", bond)
            mutate("link", "set", "dev", name, "mtu", str(config["mtu"]))
            mutate("link", "set", "dev", name, "up")
        mutate(
            "link",
            "set",
            "dev",
            bond,
            "type",
            "bond",
            "primary",
            config["primary"],
        )
        mutate("link", "set", "dev", bond, "mtu", str(config["mtu"]))
        mutate("link", "set", "dev", bond, "up")
        if "vlan_id" in config:
            create(
                vlan,
                "vlan",
                "link",
                "add",
                "link",
                bond,
                "name",
                vlan,
                "type",
                "vlan",
                "id",
                str(config["vlan_id"]),
            )
        owned_links(state, query)
        mutate("link", "set", "dev", vlan, "addrgenmode", "none")
        mutate("link", "set", "dev", vlan, "mtu", str(config["mtu"]))
        mutate("address", "add", config["address"], "dev", vlan)
        mutate("link", "set", "dev", vlan, "up")
        links = owned_links(state, query)
        for name in (bond, vlan, *state["runtime"]["touched"]):
            if (
                links[name]["mtu"] != config["mtu"]
                or "UP" not in links[name]["flags"]
            ):
                raise ValueError("Runtime MTU/admin state differs: " + name)
        if any(
            links[m["name"]].get("master") != bond for m in config["members"]
        ):
            raise ValueError("Runtime bond membership differs")
        info = links[bond]["linkinfo"]["info_data"]
        if info.get("mode") != "active-backup" or info.get("primary") != (
            config["primary"]
        ):
            raise ValueError("Runtime bond mode/primary differs")
        address = query("-j", "address", "show", "dev", vlan)
        expected = ipaddress.IPv4Interface(config["address"])
        if len(address) != 1 or not any(
            a.get("local") == str(expected.ip)
            and a.get("prefixlen") == expected.network.prefixlen
            for a in address[0]["addr_info"]
        ):
            raise ValueError("Runtime VLAN address differs")
        state["runtime_observation"] = observation(query)
        state["status"] = "ready"
        persist(state)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as error:
        state["status"] = "setup-failed"
        state["setup_error"] = str(error)
        persist(state)
        restore(state, persist, net, query, mutate)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("setup", "restore"))
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    try:
        if os.geteuid() != 0:
            raise ValueError("Runtime networking requires root")
        if args.state.is_symlink() or args.state.stat().st_uid != 0:
            raise ValueError("Require a root-owned regular state file")
        if not args.state.is_file() or args.state.stat().st_mode & 0o077:
            raise ValueError("Require a private regular state file")
        lock = os.open(
            str(args.state) + ".lock",
            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(lock, "w") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            state = json.loads(args.state.read_text())
            action = setup if args.action == "setup" else restore
            action(state, lambda s: save(args.state, s))
        print("PASS: runtime network " + state["status"])
        return 0
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as error:
        print("FAIL: " + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
