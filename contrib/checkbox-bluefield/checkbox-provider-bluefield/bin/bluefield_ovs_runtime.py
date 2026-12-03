#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Temporary physical DOCA port lifecycle for OVS traffic scenarios.

The caller holds the saved-state lock and supplies atomic persistence (for
example bluefield_network_runtime.save). No addressing or traffic is configured
by this foundation. Restore can be retried using the same persisted state.
"""

from contextlib import contextmanager
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import uuid

import bluefield_network_runtime as network
import bluefield_network_trial as trial
import bluefield_ovs_init as ovs


def validate(config):
    if not isinstance(config, dict) or set(config) != {
        "hostname",
        "member",
        "bridge",
        "policy",
        "management_peer_ip",
    }:
        raise ValueError(
            "Supply exactly the physical OVS configuration fields"
        )
    # Follow the existing runtime name, identity and IPv4 validation rules.
    member = config["member"]
    if not isinstance(member, dict) or set(member) != {"name", "mac", "pci"}:
        raise ValueError("Supply physical member name, MAC and PCI")
    for value, pattern in (
        (config["hostname"], r"[A-Za-z0-9][A-Za-z0-9-]*"),
        (member["name"], r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}"),
        (config["bridge"], r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}"),
        (member["mac"], r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}"),
        (member["pci"], r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]"),
    ):
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise ValueError("Invalid OVS hostname, interface or identity")
    if member["name"] == config["bridge"]:
        raise ValueError("Bridge and physical interface must be distinct")
    peer = ipaddress.IPv4Address(config["management_peer_ip"])
    if any(
        (
            peer.is_unspecified,
            peer.is_multicast,
            peer.is_loopback,
            peer.is_link_local,
        )
    ):
        raise ValueError("Require a usable management IPv4 peer")
    policy = ovs.read_expectations(json.dumps(config["policy"]))
    if policy["other_config"].get("doca-init") != "true":
        raise ValueError("Physical DOCA scenario requires doca-init=true")
    return config


def identity(state, net):
    config = validate(state["config"])
    member = config["member"]
    name = member["name"]
    if (
        state["schema_version"] != 1
        or state["kind"] != "ovs-physical"
        or config["hostname"] != socket.gethostname().split(".", 1)[0]
        or state["boot_id"]
        != Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        or state["kernel"] != os.uname().release
        or (net / name / "device").resolve(strict=True).name != member["pci"]
        or trial.discover_interfaces(net).get(name, {}).get("driver")
        != "mlx5_core"
        or (net / name / "phys_port_name").read_text().strip()
        not in ("p0", "p1")
    ):
        raise ValueError("Physical OVS host, boot or device identity changed")
    return config


def management(config, interfaces, query):
    route = query("-j", "-4", "route", "get", config["management_peer_ip"])
    if len(route) != 1 or route[0].get("dev") not in interfaces:
        raise ValueError("Independent management route lost")
    return route


def capture(config, net=Path("/sys/class/net"), query=trial.collect):
    validate(config)
    state = {
        "schema_version": 1,
        "kind": "ovs-physical",
        "config": config,
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "kernel": os.uname().release,
    }
    identity(state, net)
    drivers = trial.discover_interfaces(net)
    interfaces = []
    for driver in ("mlxbf_gige", "virtio_net"):
        matches = [
            name
            for name, value in drivers.items()
            if value["driver"] == driver
            and (
                driver != "virtio_net" or value["parent_driver"] == "bf-tmfifo"
            )
        ]
        if len(matches) != 1:
            raise ValueError("Require unique OOB and tmfifo management links")
        interfaces.extend(matches)
    state["management_interfaces"] = sorted(interfaces)
    state["management_route"] = management(config, interfaces, query)
    state["network"] = network.observation(query)
    state["ovs"] = ovs.snapshot()
    member, bridge = config["member"]["name"], config["bridge"]
    rows = [r for r in state["network"]["links"] if r["ifname"] == member]
    addresses = [
        r for r in state["network"]["addresses"] if r["ifname"] == member
    ]
    if (
        len(rows) != 1
        or len(addresses) != 1
        or addresses[0]["addr_info"]
        or addresses[0]["ifindex"] != rows[0]["ifindex"]
        or type(rows[0]["ifindex"]) is not int
        or rows[0]["address"] != config["member"]["mac"]
        or rows[0].get("master")
        or rows[0].get("linkinfo")
        or (net / member / "master").exists()
        or list((net / member).glob("upper_*"))
        or (net / bridge).exists()
        or member in interfaces
        or bridge in interfaces
        or Path("/proc/sys/net/ipv6/conf", member, "disable_ipv6")
        .read_text()
        .strip()
        != "1"
    ):
        raise ValueError("Require an unused, address-free IPv6-disabled port")
    state["ifindex"] = rows[0]["ifindex"]
    for table in ("Bridge", "Port", "Interface"):
        if any(name in state["ovs"][table] for name in (member, bridge)):
            raise ValueError("Physical port or bridge already exists in OVS")
    globals_ = list(state["ovs"]["Open_vSwitch"].values())
    if len(globals_) != 1 or any(
        globals_[0]["other_config"].get(key) != value
        for key, value in config["policy"]["other_config"].items()
    ):
        raise ValueError("OVS global policy mismatch")
    state.update(status="captured", restored=False, owner=uuid.uuid4().hex)
    return state


def references(value):
    return (
        {ovs.decode(v) for v in value} if isinstance(value, list) else {value}
    )


def owned(state):
    """Reject foreign attachments and drift before deleting any OVS object."""
    current = ovs.snapshot()
    config = state["config"]
    bridge, member = config["bridge"], config["member"]["name"]
    marker = {"checkbox-owner": state["owner"]}
    record = current["Bridge"].get(bridge)
    if record is not None:
        if (
            record["external_ids"] != marker
            or record["datapath_type"] != config["policy"]["datapath_type"]
        ):
            raise ValueError("Temporary bridge ownership or datapath changed")
        if references(record["ports"]) != {
            current["Port"].get(name, {}).get("_uuid")
            for name in (bridge, member)
        }:
            raise ValueError("Unexpected ports on temporary bridge")
        for name, kind in ((bridge, "internal"), (member, "doca")):
            port = current["Port"].get(name, {})
            interface = current["Interface"].get(name, {})
            if (
                port.get("external_ids") != marker
                or interface.get("external_ids") != marker
                or interface.get("type") != kind
                or interface.get("options") != {}
                or port.get("bond_mode") != []
                or port.get("tag") != []
                or port.get("trunks") != []
                or references(port.get("interfaces", []))
                != {interface.get("_uuid")}
            ):
                raise ValueError(
                    "Temporary port ownership/configuration changed"
                )
    # Strip verified owned objects and compare preserved configuration.
    baseline = {table: dict(rows) for table, rows in current.items()}
    if record is not None:
        baseline["Bridge"].pop(bridge)
        for table in ("Port", "Interface"):
            for name in (bridge, member):
                baseline[table].pop(name)
    if ovs.canonical(baseline) != ovs.canonical(state["ovs"]):
        raise ValueError(
            "Pre-existing OVS configuration changed or orphan found"
        )
    return record is not None


def guard(state, net, query):
    config = identity(state, net)
    links = query("-d", "-j", "link", "show")
    member = [r for r in links if r["ifname"] == config["member"]["name"]]
    if len(member) != 1 or member[0]["ifindex"] != state["ifindex"]:
        raise ValueError("Physical interface was replaced")
    management(config, state["management_interfaces"], query)


def restore(state, persist, net=Path("/sys/class/net"), query=trial.collect):
    if state["status"] not in (
        "setting-up",
        "ready",
        "setup-failed",
        "restoring",
        "restore-failed",
        "restored",
    ):
        raise ValueError("State does not authorise OVS restoration")
    state.update(status="restoring", restored=False)
    persist(state)
    try:
        guard(state, net, query)
        if owned(state):
            bridge = state["config"]["bridge"]
            current = network.observation(query)
            bridge_rows = [
                r for r in current["links"] if r["ifname"] == bridge
            ]
            indices = {r["ifindex"] for r in bridge_rows}
            if any(
                r["addr_info"]
                for r in current["addresses"]
                if r["ifname"] == bridge
            ) or any(
                r.get("master") == bridge or r.get("link_index") in indices
                for r in current["links"]
                if r["ifname"] != bridge
            ):
                raise ValueError("Foreign network configuration on OVS bridge")
            ovs.query("--if-exists", "del-br", state["config"]["bridge"])
        if owned(state):
            raise ValueError("Temporary OVS bridge still present")
        after = network.observation(query)
        state["restoration"] = after
        if network.comparable(after) != network.comparable(state["network"]):
            raise ValueError("Original network configuration not restored")
        guard(state, net, query)
        state.update(status="restored", restored=True)
        persist(state)
    except BaseException as error:
        state.update(status="restore-failed", restore_error=str(error))
        persist(state)
        raise


def setup(state, persist, net=Path("/sys/class/net"), query=trial.collect):
    if state["status"] != "captured":
        raise ValueError("OVS setup requires an unused captured state")
    guard(state, net, query)
    if network.comparable(network.observation(query)) != network.comparable(
        state["network"]
    ):
        raise ValueError("Network changed since capture")
    if ovs.canonical(ovs.snapshot()) != ovs.canonical(state["ovs"]):
        raise ValueError("OVS changed since capture")
    config = state["config"]
    bridge, member = config["bridge"], config["member"]["name"]
    marker = "external_ids:checkbox-owner=" + state["owner"]
    # Recheck unused-port and global-policy prerequisites, including sysfs
    # uppers and IPv6, immediately before changing anything.
    fresh = capture(config, net, query)
    if fresh["ifindex"] != state["ifindex"]:
        raise ValueError("Physical interface changed since capture")
    state.update(status="setting-up", restored=False)
    persist(state)
    try:
        # One atomic transaction: a timeout can commit, hence the saved intent
        # and unconditional ownership-checked restore in the failure path.
        ovs.query(
            "add-br",
            bridge,
            "--",
            "set",
            "Bridge",
            bridge,
            "datapath_type=" + config["policy"]["datapath_type"],
            marker,
            "--",
            "set",
            "Port",
            bridge,
            marker,
            "--",
            "set",
            "Interface",
            bridge,
            "type=internal",
            marker,
            "--",
            "add-port",
            bridge,
            member,
            "--",
            "set",
            "Port",
            member,
            marker,
            "--",
            "set",
            "Interface",
            member,
            "type=doca",
            marker,
        )
        if not owned(state):
            raise ValueError("Temporary bridge missing after creation")
        bridges = ovs.rows("Bridge", "name,datapath_id")
        datapath = bridges.get(bridge, {}).get("datapath_id")
        if not isinstance(datapath, str) or not re.fullmatch(
            r"[0-9a-fA-F]{16}", datapath
        ):
            raise ValueError("OVS bridge datapath did not initialize")
        interfaces = ovs.rows("Interface", "name,type,ofport,error")
        for name, kind in ((bridge, "internal"), (member, "doca")):
            row = interfaces.get(name, {})
            if (
                row.get("type") != kind
                or type(row.get("ofport")) is not int
                or row["ofport"] <= 0
                or row.get("error") not in ([], "")
            ):
                raise ValueError("OVS interface failed to initialize: " + name)
        guard(state, net, query)
        state.update(
            status="ready",
            initialization={
                "bridge": bridges[bridge],
                "interfaces": {
                    name: interfaces[name] for name in (bridge, member)
                },
            },
        )
        persist(state)
    except BaseException as error:
        state.update(status="setup-failed", setup_error=str(error))
        persist(state)
        restore(state, persist, net, query)
        raise


@contextmanager
def configured(
    config, persist, net=Path("/sys/class/net"), query=trial.collect
):
    """Hold a ready bridge; always attempt verified restoration."""
    state = capture(config, net, query)
    persist(state)
    setup(state, persist, net, query)
    try:
        yield state
    finally:
        restore(state, persist, net, query)
