#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Temporary physical DOCA port lifecycle for OVS traffic scenarios.

The caller holds the saved-state lock and supplies atomic persistence (for
example bluefield_network_runtime.save). No addressing or traffic is configured
by this foundation. Restore can be retried using the same persisted state.
"""

from contextlib import contextmanager
import copy
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time
import uuid

import bluefield_network_runtime as network
import bluefield_network_trial as trial
import dpu_ovs_init as ovs


def validate(config):
    keys = {
        "hostname",
        "member",
        "bridge",
        "policy",
        "management_peer_ip",
    }
    bond_keys = (keys - {"member"}) | {"members", "bond", "primary"}
    optional = {"vlan_id", "representor", "hw_offload"}
    if not isinstance(config, dict) or set(config) - optional not in (
        keys,
        bond_keys,
    ):
        raise ValueError(
            "Supply exactly the physical OVS configuration fields"
        )
    # Follow the existing runtime name, identity and IPv4 validation rules.
    members = physicals(config)
    if "vlan_id" in config and (
        type(config["vlan_id"]) is not int
        or not 1 <= config["vlan_id"] <= 4094
    ):
        raise ValueError("Require VLAN ID 1–4094")
    if "representor" in config and (
        "members" in config
        or not isinstance(config["representor"], str)
        or not re.fullmatch(r"pf[01]vf[0-9]{1,3}", config["representor"])
    ):
        raise ValueError("Require a pfNvfM representor on a physical path")
    if "hw_offload" in config and config["hw_offload"] is not True:
        raise ValueError("hw_offload must be true when supplied")
    if "members" in config:
        if (
            not isinstance(members, list)
            or len(members) != 2
            or any(not isinstance(m, dict) for m in members)
            or any(
                len({m.get(k) for m in members}) != 2
                for k in ("name", "mac", "pci")
            )
            or config["primary"] not in [m.get("name") for m in members]
            or not isinstance(config["bond"], str)
            or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}", config["bond"]
            )
            or config["bond"]
            in [config["bridge"], *[m.get("name") for m in members]]
        ):
            raise ValueError(
                "Require two distinct OVS bond members and primary"
            )
    for member in members:
        validate_member(config, member)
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


def physicals(config):
    return config["members"] if "members" in config else [config["member"]]


def validate_member(config, member):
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


def identity(state, net):
    config = validate(state["config"])
    if (
        state["schema_version"] != 1
        or state["kind"]
        != ("ovs-bond" if "members" in config else "ovs-physical")
        or config["hostname"] != socket.gethostname().split(".", 1)[0]
        or state["boot_id"]
        != Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        or state["kernel"] != os.uname().release
    ):
        raise ValueError("Physical OVS host, boot or device identity changed")
    drivers = trial.discover_interfaces(net)
    for member in physicals(config):
        name = member["name"]
        if (
            (net / name / "device").resolve(strict=True).name != member["pci"]
            or drivers.get(name, {}).get("driver") != "mlx5_core"
            or (net / name / "phys_port_name").read_text().strip()
            not in ("p0", "p1")
        ):
            raise ValueError(
                "Physical OVS host, boot or device identity changed"
            )
    if "representor" in config:
        name = config["representor"]
        if (
            drivers.get(name, {}).get("driver") != "mlx5_core"
            or (net / name / "phys_port_name").read_text().strip() != name
        ):
            raise ValueError("VF representor missing or identity changed")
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
        "kind": "ovs-bond" if "members" in config else "ovs-physical",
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
    indices = {}
    for member in physicals(config):
        indices[member["name"]] = capture_member(
            state, member, interfaces, net
        )
    if "members" in config:
        state["ifindices"] = indices
        if (net / config["bond"]).exists():
            raise ValueError("OVS bond name already exists")
        state["lag_resource_allocation"] = lag_resource_allocation(
            config["members"][0]["pci"]
        )
    else:
        state["ifindex"] = next(iter(indices.values()))
    if "representor" in config:
        name = config["representor"]
        rows = [r for r in state["network"]["links"] if r["ifname"] == name]
        if (
            len(rows) != 1
            or rows[0].get("master")
            or (net / name / "master").exists()
            or name in interfaces
        ):
            raise ValueError("Require an unused VF representor")
        state["representor_ifindex"] = rows[0]["ifindex"]
    for table in ("Bridge", "Port", "Interface"):
        if any(name in state["ovs"][table] for name in object_names(config)):
            raise ValueError("Physical port or bridge already exists in OVS")
    globals_ = list(state["ovs"]["Open_vSwitch"].values())
    if len(globals_) != 1 or any(
        globals_[0]["other_config"].get(key) != value
        for key, value in config["policy"]["other_config"].items()
    ):
        raise ValueError("OVS global policy mismatch")
    if config.get("hw_offload"):
        # Only enable (and later remove) offload when it is not already on.
        state["hw_offload_change"] = (
            globals_[0]["other_config"].get("hw-offload") != "true"
        )
    state.update(status="captured", restored=False, owner=uuid.uuid4().hex)
    return state


def object_names(config):
    return [
        config["bridge"],
        *[m["name"] for m in physicals(config)],
        *([config["bond"]] if "bond" in config else []),
        *([config["representor"]] if "representor" in config else []),
    ]


def ports(config):
    """Bridge port names and the interfaces each port holds.

    A bond is a kernel bond over the physical members (hardware LAG),
    attached to OVS as one DOCA port, as NVIDIA documents for BlueField.
    """
    members = [m["name"] for m in physicals(config)]
    result = {config["bridge"]: [config["bridge"]]}
    if "bond" in config:
        result[config["bond"]] = [config["bond"]]
    else:
        result[members[0]] = members
    if "representor" in config:
        result[config["representor"]] = [config["representor"]]
    return result


def without_offload(snapshot, state):
    """Hide a run-owned hw-offload change from preserved-config checks."""
    if not state.get("hw_offload_set"):
        return snapshot
    result = copy.deepcopy(snapshot)
    for row in result["Open_vSwitch"].values():
        if isinstance(row.get("other_config"), dict):
            row["other_config"].pop("hw-offload", None)
    return result


def restart_ovs(run=subprocess.run, sleep=time.sleep, attempts=30):
    """Restart OVS so hw-offload applies, then wait for the database."""
    run(
        ["systemctl", "restart", "openvswitch-switch"],
        check=True,
        timeout=120,
    )
    for _ in range(attempts):
        if (
            run(
                ["ovs-vsctl", "--timeout=5", "show"],
                capture_output=True,
                timeout=10,
            ).returncode
            == 0
        ):
            return
        sleep(2)
    raise ValueError("OVS did not return after restart")


def set_offload(state, persist, enable, restart=restart_ovs):
    if enable:
        # Journal intent first: a restart can fail after the change applies.
        state["hw_offload_set"] = True
        persist(state)
        ovs.query("set", "Open_vSwitch", ".", "other_config:hw-offload=true")
    else:
        ovs.query("remove", "Open_vSwitch", ".", "other_config", "hw-offload")
    restart()
    if not enable:
        state["hw_offload_set"] = False
        persist(state)


def capture_member(state, member_config, interfaces, net):
    config = state["config"]
    member, bridge = member_config["name"], config["bridge"]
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
        or rows[0]["address"] != member_config["mac"]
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
    return rows[0]["ifindex"]


def references(value):
    return (
        {ovs.decode(v) for v in value} if isinstance(value, list) else {value}
    )


BOND_UPDELAY_MS = 30000
INFINIBAND = Path("/sys/class/infiniband")


def lag_resource_allocation(pci, run=subprocess.run):
    """Require the firmware LAG allocation that hardware LAG needs.

    With the device default, firmware rejects the hash-mode LAG that the
    kernel requests when both uplinks join a bond. Only read the setting:
    changing it needs provisioning and a BlueField system reset.
    """
    try:
        result = run(
            ["mlxconfig", "-d", pci, "-e", "q", "LAG_RESOURCE_ALLOCATION"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(
            "Cannot read firmware LAG_RESOURCE_ALLOCATION: " + str(error)
        )
    match = re.search(
        r"^\*?\s*LAG_RESOURCE_ALLOCATION\s+\S+\s+(\S+)\s+\S+\s*$",
        result.stdout,
        re.MULTILINE,
    )
    if result.returncode or not match:
        raise ValueError("Cannot read firmware LAG_RESOURCE_ALLOCATION")
    current = match.group(1)
    if not current.endswith("(1)"):
        raise ValueError(
            "Hardware LAG requires firmware LAG_RESOURCE_ALLOCATION=1 "
            "(PRE_ALLOCATION); current value is " + current
        )
    return current


def options(config, name):
    """OVS interface options for a run-owned port."""
    if name == config.get("bond"):
        return {"dpdk-lsc-interrupt": "true"}
    return {}


def kernel_bond(state, query):
    """Return the run-owned kernel bond link, or None if it is absent."""
    config = state["config"]
    bond = config["bond"]
    members = {m["name"] for m in physicals(config)}
    links = {r["ifname"]: r for r in query("-d", "-j", "link", "show")}
    if any(
        r.get("master") == bond and name not in members
        for name, r in links.items()
    ):
        raise ValueError("Foreign attachment to temporary kernel bond")
    row = links.get(bond)
    if row is None:
        return None
    info = row.get("linkinfo", {})
    expected = state["kernel_bond"].get("ifindex", row["ifindex"])
    if (
        info.get("info_kind") != "bond"
        or info.get("info_data", {}).get("mode") != "active-backup"
        or row["ifindex"] != expected
        or row.get("master")
    ):
        raise ValueError("Temporary kernel bond ownership changed")
    return row


def create_bond(
    state,
    persist,
    query,
    infiniband=None,
    sleep=None,
    attempts=15,
):
    """Create the kernel active-backup bond; journal each step first."""
    infiniband = INFINIBAND if infiniband is None else infiniband
    sleep = time.sleep if sleep is None else sleep
    config = state["config"]
    bond = config["bond"]
    state["kernel_bond"] = {"members": [], "restored": False}
    persist(state)
    network.change(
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
    row = kernel_bond(state, query)
    if row is None:
        raise ValueError("Kernel bond missing after creation")
    state["kernel_bond"]["ifindex"] = row["ifindex"]
    persist(state)
    primary = next(
        m["mac"] for m in physicals(config) if m["name"] == config["primary"]
    )
    network.change("link", "set", "dev", bond, "addrgenmode", "none")
    network.change("link", "set", "dev", bond, "address", primary)
    for member in physicals(config):
        name = member["name"]
        state["kernel_bond"]["members"].append(name)
        persist(state)
        network.change("link", "set", "dev", name, "down")
        network.change("link", "set", "dev", name, "master", bond)
        network.change("link", "set", "dev", name, "up")
    # Set after enslaving: an updelay at enslave time delays the first
    # member too. It delays failback to a DOCA member that reports link up
    # before it forwards.
    network.change(
        "link",
        "set",
        "dev",
        bond,
        "type",
        "bond",
        "primary",
        config["primary"],
        "updelay",
        str(BOND_UPDELAY_MS),
    )
    network.change("link", "set", "dev", bond, "up")
    links = {r["ifname"]: r for r in query("-d", "-j", "link", "show")}
    info = kernel_bond(state, query)["linkinfo"]["info_data"]
    if (
        any(links[m["name"]].get("master") != bond for m in physicals(config))
        or info.get("primary") != config["primary"]
    ):
        raise ValueError("Kernel bond membership or primary differs")
    devices = []
    for _ in range(attempts):
        devices = (
            sorted(p.name for p in infiniband.iterdir())
            if infiniband.is_dir()
            else []
        )
        if any("bond" in name for name in devices):
            break
        sleep(1)
    state["kernel_bond"]["infiniband"] = devices
    persist(state)
    # mlx5 registers a bond RDMA device only once firmware creates the
    # hardware LAG; without it the bond is software-only.
    if not any("bond" in name for name in devices):
        raise ValueError(
            "Hardware LAG not active: no mlx5 bond RDMA device; check "
            "LAG_RESOURCE_ALLOCATION and the kernel log for CREATE_LAG"
        )


def delete_bond(state, persist, query):
    """Delete the run-owned kernel bond and return members to capture."""
    journal = state.get("kernel_bond")
    if journal is None or journal.get("restored"):
        return
    bond = state["config"]["bond"]
    if kernel_bond(state, query) is not None:
        network.change("link", "delete", "dev", bond)
    if kernel_bond(state, query) is not None:
        raise ValueError("Temporary kernel bond still present")
    original = {r["ifname"]: r for r in state["network"]["links"]}
    for name in journal["members"]:
        row = original[name]
        network.change("link", "set", "dev", name, "down")
        network.change("link", "set", "dev", name, "address", row["address"])
        network.change("link", "set", "dev", name, "mtu", str(row["mtu"]))
        if "UP" in row.get("flags", []):
            network.change("link", "set", "dev", name, "up")
    journal["restored"] = True
    persist(state)


def owned(state):
    """Reject foreign attachments and drift before deleting any OVS object."""
    current = ovs.snapshot()
    config = state["config"]
    bridge = config["bridge"]
    owned_ports = ports(config)
    tagged = {bridge, config.get("representor")}
    marker = {"checkbox-owner": state["owner"]}
    record = current["Bridge"].get(bridge)
    if record is not None:
        if (
            record["external_ids"] != marker
            or record["datapath_type"] != config["policy"]["datapath_type"]
        ):
            raise ValueError("Temporary bridge ownership or datapath changed")
        if references(record["ports"]) != {
            current["Port"].get(name, {}).get("_uuid") for name in owned_ports
        }:
            raise ValueError("Unexpected ports on temporary bridge")
        for name, names in owned_ports.items():
            port = current["Port"].get(name, {})
            if (
                port.get("external_ids") != marker
                or port.get("bond_mode") != []
                or port.get("tag")
                != (config.get("vlan_id", []) if name in tagged else [])
                or port.get("trunks") != []
                or port.get("other_config", {}) != {}
                or references(port.get("interfaces", []))
                != {
                    current["Interface"].get(n, {}).get("_uuid") for n in names
                }
            ):
                raise ValueError(
                    "Temporary port ownership/configuration changed"
                )
            for n in names:
                interface = current["Interface"].get(n, {})
                if (
                    interface.get("external_ids") != marker
                    or interface.get("type")
                    != ("internal" if n == bridge else "doca")
                    or interface.get("options") != options(config, n)
                ):
                    raise ValueError(
                        "Temporary port ownership/configuration changed"
                    )
    # Strip verified owned objects and compare preserved configuration.
    baseline = {table: dict(rows) for table, rows in current.items()}
    if record is not None:
        baseline["Bridge"].pop(bridge)
        for table in ("Port", "Interface"):
            for name in object_names(config):
                baseline[table].pop(name, None)
    if ovs.canonical(without_offload(baseline, state)) != ovs.canonical(
        state["ovs"]
    ):
        raise ValueError(
            "Pre-existing OVS configuration changed or orphan found"
        )
    return record is not None


def guard(state, net, query):
    config = identity(state, net)
    links = query("-d", "-j", "link", "show")
    for item in physicals(config):
        name = item["name"]
        member = [r for r in links if r["ifname"] == name]
        expected = (
            state["ifindices"][name]
            if "ifindices" in state
            else state["ifindex"]
        )
        if len(member) != 1 or member[0]["ifindex"] != expected:
            raise ValueError("Physical interface was replaced")
    management(config, state["management_interfaces"], query)


def restore(
    state,
    persist,
    net=Path("/sys/class/net"),
    query=trial.collect,
    restart=restart_ovs,
):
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
            rows = {r["ifname"]: r for r in current["links"]}
            if any(
                r["addr_info"]
                for r in current["addresses"]
                if r["ifname"] == bridge
            ) or any(
                r.get("master") == bridge
                or network.parent_index(r, rows) in indices
                for r in current["links"]
                if r["ifname"] != bridge
            ):
                raise ValueError("Foreign network configuration on OVS bridge")
            ovs.query("--if-exists", "del-br", state["config"]["bridge"])
        if owned(state):
            raise ValueError("Temporary OVS bridge still present")
        delete_bond(state, persist, query)
        if state.get("hw_offload_set"):
            set_offload(state, persist, False, restart)
        state["ovs_restoration"] = ovs.snapshot()
        if ovs.canonical(state["ovs_restoration"]) != ovs.canonical(
            state["ovs"]
        ):
            raise ValueError("Original OVS configuration not restored")
        guard(state, net, query)
        after = network.observation(query)
        state["restoration"] = after
        original_links = {r["ifname"]: r for r in state["network"]["links"]}
        current_links = {r["ifname"]: r for r in after["links"]}
        mtu_changed = False
        # Detaching an OVS/DOCA port can leave its physical MTU changed.
        for member in physicals(state["config"]):
            name = member["name"]
            original = original_links[name]
            current = current_links.get(name)
            if not current or current["ifindex"] != original["ifindex"]:
                raise ValueError(f"Physical interface {name} was replaced")
            if current["mtu"] != original["mtu"]:
                if current.get("master"):
                    raise ValueError(f"Physical interface {name} is attached")
                network.change(
                    "link", "set", "dev", name, "mtu", str(original["mtu"])
                )
                mtu_changed = True
        if mtu_changed:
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


def setup(
    state,
    persist,
    net=Path("/sys/class/net"),
    query=trial.collect,
    restart=restart_ovs,
):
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
    bridge = config["bridge"]
    members = [m["name"] for m in physicals(config)]
    marker = "external_ids:checkbox-owner=" + state["owner"]
    # Recheck unused-port and global-policy prerequisites, including sysfs
    # uppers and IPv6, immediately before changing anything.
    fresh = capture(config, net, query)
    if (fresh.get("ifindex"), fresh.get("ifindices")) != (
        state.get("ifindex"),
        state.get("ifindices"),
    ):
        raise ValueError("Physical interface changed since capture")
    state.update(status="setting-up", restored=False)
    persist(state)
    try:
        if state.get("hw_offload_change"):
            set_offload(state, persist, True, restart)
            guard(state, net, query)
        if "bond" in config:
            create_bond(state, persist, query)
            restart()
            guard(state, net, query)
        # One atomic transaction: a timeout can commit, hence the saved intent
        # and unconditional ownership-checked restore in the failure path.
        command = [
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
            (
                "tag=" + str(config["vlan_id"])
                if "vlan_id" in config
                else "tag=[]"
            ),
            "--",
            "set",
            "Interface",
            bridge,
            "type=internal",
            marker,
        ]
        uplink = config.get("bond", members[0])
        command += [
            "--",
            "add-port",
            bridge,
            uplink,
            "--",
            "set",
            "Port",
            uplink,
            marker,
        ]
        doca = [uplink]
        if "representor" in config:
            representor = config["representor"]
            doca.append(representor)
            command += [
                "--",
                "add-port",
                bridge,
                representor,
                "--",
                "set",
                "Port",
                representor,
                marker,
                (
                    "tag=" + str(config["vlan_id"])
                    if "vlan_id" in config
                    else "tag=[]"
                ),
            ]
        for member in doca:
            command += ["--", "set", "Interface", member, "type=doca", marker]
            command += [
                "options:" + k + "=" + v
                for k, v in options(config, member).items()
            ]
        ovs.query(*command)
        if not owned(state):
            raise ValueError("Temporary bridge missing after creation")
        bridges = ovs.rows("Bridge", "name,datapath_id")
        datapath = bridges.get(bridge, {}).get("datapath_id")
        if not isinstance(datapath, str) or not re.fullmatch(
            r"[0-9a-fA-F]{16}", datapath
        ):
            raise ValueError("OVS bridge datapath did not initialize")
        interfaces = ovs.rows("Interface", "name,type,ofport,error")
        for name, kind in [
            (bridge, "internal"),
            *[(m, "doca") for m in doca],
        ]:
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
            configured_ovs=ovs.snapshot(),
            initialization={
                "bridge": bridges[bridge],
                "interfaces": {
                    name: interfaces[name] for name in (bridge, *doca)
                },
            },
        )
        persist(state)
    except BaseException as error:
        state.update(status="setup-failed", setup_error=str(error))
        persist(state)
        restore(state, persist, net, query, restart)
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
