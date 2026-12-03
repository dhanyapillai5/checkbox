#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Validate IPv4 endpoint settings before an OVS traffic trial."""

import ipaddress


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
