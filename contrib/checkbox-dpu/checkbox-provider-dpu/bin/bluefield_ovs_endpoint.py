#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Validate and restore IPv4 addressing on an owned OVS internal interface.

The caller holds the state lock and restores this endpoint before removing the
OVS bridge. MTU and IPv6 prerequisites must be configured by the caller.
"""

import ipaddress
from pathlib import Path

import bluefield_network_runtime as network
import bluefield_network_trial as trial
import bluefield_ovs_runtime as ovs


def validate(config, state):
    """Require a fresh, directly connected test subnet outside management."""
    if not isinstance(config, dict) or set(config) != {
        "address",
        "peer_ip",
        "mtu",
    }:
        raise ValueError("Supply exactly address, peer_ip and mtu")
    if (
        not isinstance(config["address"], str)
        or "/" not in config["address"]
        or not isinstance(config["peer_ip"], str)
        or type(config["mtu"]) is not int
        or not 1280 <= config["mtu"] <= 9216
    ):
        raise ValueError(
            "Require explicit IPv4 prefix, peer and MTU 1280–9216"
        )
    local = ipaddress.IPv4Interface(config["address"])
    peer = ipaddress.IPv4Address(config["peer_ip"])
    for address in (local.ip, peer):
        if (
            address.is_unspecified
            or address.is_multicast
            or address.is_loopback
            or address.is_link_local
            or (
                local.network.prefixlen < 31
                and address
                in (
                    local.network.network_address,
                    local.network.broadcast_address,
                )
            )
        ):
            raise ValueError("Require usable unicast test endpoints")
    if peer == local.ip or peer not in local.network:
        raise ValueError("Require distinct endpoints on the same subnet")
    management = ipaddress.IPv4Address(state["config"]["management_peer_ip"])
    if management in local.network:
        raise ValueError("Test subnet overlaps management peer")
    for row in state["network"]["addresses"]:
        for entry in row["addr_info"]:
            current = ipaddress.ip_interface(
                "{}/{}".format(entry["local"], entry["prefixlen"])
            )
            if current.version == 4 and local.network.overlaps(
                current.network
            ):
                raise ValueError("Test subnet overlaps existing addressing")
    return config


def observe(state, net, query):
    ovs.guard(state, net, query)
    if not ovs.owned(state):
        raise ValueError("Endpoint requires the owned OVS bridge")
    name = state["config"]["bridge"]
    links = query("-d", "-j", "link", "show", "dev", name)
    addresses = query("-j", "address", "show", "dev", name)
    if len(links) != 1 or len(addresses) != 1:
        raise ValueError("Ambiguous OVS internal interface observation")
    link, address = links[0], addresses[0]
    if (
        link["ifname"] != name
        or address["ifname"] != name
        or address["ifindex"] != link["ifindex"]
    ):
        raise ValueError("OVS internal interface identity mismatch")
    return link, address["addr_info"]


def restore(
    state,
    persist,
    net=Path("/sys/class/net"),
    query=trial.collect,
    mutate=network.change,
):
    journal = state["endpoint"]
    journal.update(status="restoring", restored=False)
    persist(state)
    link, addresses = observe(state, net, query)
    config = journal["config"]
    local = ipaddress.IPv4Interface(config["address"])
    if (
        link["ifindex"] != journal["ifindex"]
        or link["mtu"] != config["mtu"]
        or any(
            a.get("family") != "inet"
            or a.get("local") != str(local.ip)
            or a.get("prefixlen") != local.network.prefixlen
            for a in addresses
        )
    ):
        raise ValueError("Endpoint identity, MTU or addressing changed")
    journal.update(status="restoring", restored=False)
    persist(state)
    try:
        name = state["config"]["bridge"]
        if addresses:
            mutate("address", "del", config["address"], "dev", name)
        mutate(
            "link", "set", "dev", name, "up" if journal["was_up"] else "down"
        )
        link, addresses = observe(state, net, query)
        if addresses or ("UP" in link["flags"]) != journal["was_up"]:
            raise ValueError("Endpoint restoration not verified")
        journal.update(status="restored", restored=True)
        persist(state)
    except BaseException as error:
        journal.update(
            status="restore-failed", restored=False, error=str(error)
        )
        persist(state)
        raise


def setup(
    state,
    config,
    persist,
    net=Path("/sys/class/net"),
    query=trial.collect,
    mutate=network.change,
):
    validate(config, state)
    if state["status"] != "ready" or "endpoint" in state:
        raise ValueError("Require ready OVS state without an endpoint journal")
    link, addresses = observe(state, net, query)
    name = state["config"]["bridge"]
    if (
        addresses
        or link["mtu"] != config["mtu"]
        or Path("/proc/sys/net/ipv6/conf", name, "disable_ipv6")
        .read_text()
        .strip()
        != "1"
    ):
        raise ValueError(
            "Require unnumbered IPv6-disabled internal port at MTU"
        )
    # Validate current addressing too, not only the retained original snapshot.
    validate(config, {**state, "network": network.observation(query)})
    state["endpoint"] = {
        "config": dict(config),
        "ifindex": link["ifindex"],
        "was_up": "UP" in link["flags"],
        "status": "setting-up",
        "restored": False,
    }
    persist(state)
    try:
        mutate("address", "add", config["address"], "dev", name)
        mutate("link", "set", "dev", name, "up")
        observed, addresses = observe(state, net, query)
        local = ipaddress.IPv4Interface(config["address"])
        if (
            observed["ifindex"] != link["ifindex"]
            or observed["mtu"] != config["mtu"]
            or "UP" not in observed["flags"]
            or len(addresses) != 1
            or addresses[0].get("local") != str(local.ip)
            or addresses[0].get("prefixlen") != local.network.prefixlen
        ):
            raise ValueError("Endpoint address setup not verified")
        route = query("-j", "-4", "route", "get", config["peer_ip"])
        if (
            len(route) != 1
            or route[0].get("dev") != name
            or route[0].get("prefsrc") != str(local.ip)
            or route[0].get("gateway")
        ):
            raise ValueError("Peer route does not use direct OVS endpoint")
        state["endpoint"].update(status="ready", route=route)
        persist(state)
    except BaseException:
        restore(state, persist, net, query, mutate)
        raise
