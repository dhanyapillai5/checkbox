#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Exercise a test-owned Netplan OVS bridge on one reviewed tagged link."""

import argparse
from hashlib import sha256
from ipaddress import IPv4Address, IPv4Interface, ip_interface
import json
import os
from pathlib import Path
import re
import signal
from subprocess import CalledProcessError
from tempfile import NamedTemporaryFile
import time
import uuid

import yaml

import bluefield_network_runtime as network
import bluefield_ovs_init as ovs
import bluefield_ovs_runtime as runtime
from bluefield_ovs_coexistence import check as coexistence, run

NET = Path("/sys/class/net")
NETPLAN = Path("/etc/netplan")
QUERY = runtime.trial.collect
POLICY = {
    "datapath_type": "netdev",
    "other_config": {"doca-init": "true", "default-datapath-type": "netdev"},
}


def configuration(config, bridge, vlan, owner, ethernet):
    member = config["member"]
    no_auto = {
        "dhcp4": False,
        "dhcp6": False,
        "accept-ra": False,
        "link-local": [],
    }
    return {
        "network": {
            "version": 2,
            "ethernets": {
                ethernet: no_auto | {"match": {"macaddress": member["mac"]}}
            },
            "bridges": {
                bridge: no_auto
                | {
                    "interfaces": [ethernet],
                    "openvswitch": {
                        "fail-mode": "standalone",
                        "external-ids": {"checkbox-owner": owner},
                    },
                }
            },
            "vlans": {
                vlan: no_auto
                | {
                    "link": bridge,
                    "id": config["vlan_id"],
                    "addresses": [config["address"]],
                    "openvswitch": {},
                }
            },
        }
    }


def netplan_files():
    return {
        str(path): sha256(path.read_bytes()).hexdigest()
        for root in (Path("/lib/netplan"), NETPLAN, Path("/run/netplan"))
        for path in root.glob("*.yaml")
    }


def existing_ethernet(member):
    current = yaml.safe_load(run("netplan", "get", log_stdout=False))[
        "network"
    ]
    # The image-only scenario never takes over an existing bridge/bond/VLAN.
    if any(current.get(section) for section in ("bridges", "bonds", "vlans")):
        raise ValueError(
            "Require image-only Netplan without bridges, bonds or VLANs"
        )
    for key, row in current.get("ethernets", {}).items():
        match = row.get("match", {})
        if not match and key != member["name"]:
            continue
        if (
            key == member["name"]
            and match.get("macaddress", member["mac"]).lower() != member["mac"]
        ):
            raise ValueError(
                "Existing Netplan ID refers to a different physical port"
            )
        if match.get("macaddress", member["mac"]).lower() != member["mac"]:
            continue
        # A wildcard/driver selector could also match this physical port.
        if "macaddress" not in match and match:
            raise ValueError(
                "Cannot exclude an existing Netplan match on the test port"
            )
        # Netplan's OVS generator uses the Ethernet ID as the port name.
        if (
            key != member["name"]
            or "driver" in match
            or match.get("name", key) != key
        ):
            raise ValueError(
                "Netplan test port ID and selectors must match its live name"
            )
        if set(row) - {
            "match",
            "set-name",
            "mtu",
            "renderer",
            "optional",
            "dhcp4",
            "dhcp6",
            "accept-ra",
            "link-local",
            "addresses",
        } or any(
            row.get(k)
            for k in ("addresses", "dhcp4", "dhcp6", "accept-ra", "link-local")
        ):
            raise ValueError("Existing test port Netplan is not address-free")
        if row.get("set-name", member["name"]) != member["name"]:
            raise ValueError("Existing Netplan would rename the test port")
    return member["name"]


def management(state, source):
    observed = runtime.management(
        state["config"], state["management_interfaces"], QUERY
    )
    original = state["management_route"]
    fields = ("dev", "gateway", "prefsrc")
    if (
        any(observed[0].get(k) != original[0].get(k) for k in fields)
        or observed[0].get("prefsrc") != source
    ):
        raise ValueError("Independent management path changed")
    return {k: observed[0].get(k) for k in fields}


def wait_route(vlan, peer, address):
    expected = {"dst": str(peer), "dev": vlan, "prefsrc": str(address.ip)}
    for _ in range(15):
        if (NET / vlan).exists():
            try:
                routes = QUERY("-j", "-4", "route", "get", str(peer))
            except CalledProcessError:
                routes = []  # Netplan may have created the link before its IP.
            if (
                len(routes) == 1
                and "gateway" not in routes[0]
                and all(routes[0].get(k) == v for k, v in expected.items())
            ):
                return expected
        time.sleep(1)
    raise ValueError(
        "Peer route does not use the Netplan OVS VLAN and test IP"
    )


def cleanup(path, payload, state, bridge, vlan, owner, files):
    runtime.identity(state, NET)
    if path.is_symlink() or path.read_bytes() != payload:
        raise ValueError("Netplan cleanup refused: overlay ownership changed")
    path.unlink()
    if netplan_files() != files:
        raise ValueError("Original Netplan changed during the trial")
    # Reapply original Netplan, even if the first apply was interrupted.
    run("netplan", "apply", timeout=60)
    observed = ovs.snapshot()
    if bridge in observed["Bridge"]:
        row = observed["Bridge"][bridge]
        permitted = {bridge, vlan, state["config"]["member"]["name"]}
        ports = {
            name
            for name, port in observed["Port"].items()
            if port["_uuid"] in runtime.references(row["ports"])
        }
        if (
            row["external_ids"].get("checkbox-owner") != owner
            or not ports <= permitted
        ):
            raise ValueError(
                "Netplan cleanup refused: unexpected bridge ownership or ports"
            )
        ovs.query("del-br", bridge)
    member = state["config"]["member"]["name"]
    original = next(
        row for row in state["network"]["links"] if row["ifname"] == member
    )
    network.change(
        "link",
        "set",
        "dev",
        member,
        "up" if "UP" in original["flags"] else "down",
    )
    if (
        netplan_files() != files
        or (NET / bridge).exists()
        or (NET / vlan).exists()
        or ovs.canonical(ovs.snapshot()) != ovs.canonical(state["ovs"])
        or network.comparable(network.observation(QUERY))
        != network.comparable(state["network"])
    ):
        raise ValueError(
            "Original Netplan, OVS or network state was not restored"
        )


def check(config):
    address = IPv4Interface(config["address"])
    peer = IPv4Address(config["peer"])
    source = str(IPv4Address(config["management_ip"]))
    manager = IPv4Address(config["management_peer_ip"])
    if (
        peer not in address.network
        or peer == address.ip
        or any(
            endpoint
            in (
                address.network.network_address,
                address.network.broadcast_address,
            )
            for endpoint in (peer, address.ip)
        )
        and address.network.prefixlen < 31
        or any(ip in address.network for ip in (IPv4Address(source), manager))
    ):
        raise ValueError("Require two test endpoints isolated from management")
    owner = uuid.uuid4().hex
    bridge, vlan = "bfn" + owner[:10], "bfv" + owner[:10]
    captured = {
        k: config[k]
        for k in ("hostname", "member", "management_peer_ip", "vlan_id")
    }
    captured.update(bridge=bridge, policy=POLICY)
    state = runtime.capture(captured)
    if state["ovs"]["Bridge"] or (NET / vlan).exists():
        raise ValueError("Require image-only OVS and an unused VLAN name")
    for row in state["network"]["addresses"]:
        if any(
            address.network.overlaps(
                ip_interface(f'{entry["local"]}/{entry["prefixlen"]}').network
            )
            for entry in row["addr_info"]
            if entry["family"] == "inet"
        ):
            raise ValueError("Test subnet overlaps an existing IPv4 network")
    ethernet = existing_ethernet(config["member"])
    files = netplan_files()
    path = NETPLAN / f"99-checkbox-{owner}.yaml"
    payload = (
        json.dumps(
            configuration(config, bridge, vlan, owner, ethernet)
        ).encode()
        + b"\n"
    )
    original_management = management(state, source)
    coexistence()
    if (
        netplan_files() != files
        or management(state, source) != original_management
        or network.comparable(network.observation(QUERY))
        != network.comparable(state["network"])
    ):
        raise ValueError("Package installation affected Netplan or management")
    # Publish the complete overlay without ever overwriting another file.
    installed = False
    try:
        with NamedTemporaryFile(dir=NETPLAN) as stream:
            stream.write(payload)
            stream.flush()
            os.link(stream.name, path)
            installed = True
        print("Test Netplan: " + payload.decode(), flush=True)
        run("netplan", "apply", timeout=60)
        if (
            ovs.query("get", "Bridge", bridge, "datapath_type").strip(' \n"')
            != "netdev"
            or ovs.query("br-to-parent", vlan).strip() != bridge
            or ovs.query("br-to-vlan", vlan).strip() != str(config["vlan_id"])
            or ovs.query("port-to-br", config["member"]["name"]).strip()
            != bridge
            or ovs.query(
                "get", "Bridge", bridge, "external_ids:checkbox-owner"
            ).strip(' \n"')
            != owner
        ):
            raise ValueError(
                "Netplan OVS bridge, port membership or VLAN differs"
            )
        route = wait_route(vlan, peer, address)
        output = run(
            "ping",
            "-4",
            "-n",
            "-I",
            vlan,
            "-c",
            "5",
            "-W",
            "2",
            "-w",
            "15",
            str(peer),
            timeout=20,
        )
        if re.findall(
            r"(\d+) packets transmitted, (\d+) received, "
            r"([\d.]+)% packet loss",
            output,
        ) not in ([("5", "5", "0")], [("5", "5", "0.0")]):
            raise ValueError("Require five replies through the Netplan bridge")
        management(state, source)
    finally:
        if installed or (
            not path.is_symlink()
            and path.is_file()
            and path.read_bytes() == payload
        ):
            cleanup(path, payload, state, bridge, vlan, owner, files)
            management(state, source)
    print(
        "Netplan OVS evidence: "
        + json.dumps(
            {
                "boot_id": state["boot_id"],
                "bridge": bridge,
                "vlan": vlan,
                "datapath": "netdev",
                "port": config["member"]["name"],
                "vlan_id": config["vlan_id"],
                "route": route,
                "management": original_management,
                "replies": 5,
                "restored": True,
                "netplan_sha256": sha256(payload).hexdigest(),
            },
            sort_keys=True,
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    args = parser.parse_args()

    def interrupted(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    check(json.loads(args.config.read_text()))


if __name__ == "__main__":
    main()
