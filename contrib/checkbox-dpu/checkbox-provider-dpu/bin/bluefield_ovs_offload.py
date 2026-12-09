#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Compare DOCA datapath counters for one explicitly identified IPv4 flow."""

from ipaddress import IPv4Address
import re
from uuid import UUID


def split_fields(text):
    """Split ODP fields on top-level commas, preserving nested match masks."""
    start = depth = 0
    fields = []
    for index, char in enumerate(text):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            fields.append(text[start:index].strip())
            start = index + 1
        if depth < 0:
            raise ValueError("Unbalanced OVS datapath field")
    if depth:
        raise ValueError("Unbalanced OVS datapath field")
    return fields + [text[start:].strip()]


def exact_match(actual, expected, mask):
    value, separator, actual_mask = actual.partition("/")
    if separator and actual_mask.lower() not in mask:
        return False
    return value == expected


def matching(dump, flow):
    protocol = flow["protocol"]
    if protocol not in ("tcp", "udp"):
        raise ValueError("Select TCP or UDP")
    for key in ("src_port", "dst_port"):
        if type(flow[key]) is not int or not 1 <= flow[key] <= 65535:
            raise ValueError("Require explicit nonzero transport ports")
    source, target = (str(IPv4Address(flow[k])) for k in ("src", "dst"))
    for key in ("ingress", "egress"):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", flow[key]):
            raise ValueError("Require explicit datapath port identifiers")
    rows = {}
    for line in dump.splitlines():
        raw, separator, actions = line.partition("actions:")
        # This slice covers direct forwarding (no recirc or tunnel actions).
        if not separator or actions.strip() != flow["egress"]:
            continue
        fields = split_fields(raw.rstrip().rstrip(","))
        if not {"offloaded:yes", "dp:doca"} <= set(fields):
            continue
        ingress = [field for field in fields if field.startswith("in_port(")]
        if ingress not in (
            [f'in_port({flow["ingress"]})'],
            [f'in_port({flow["ingress"]}/0xffffffff)'],
        ):
            continue

        def block(name):
            matched = [
                field.removeprefix(name + "(").removesuffix(")")
                for field in fields
                if field.startswith(name + "(") and field.endswith(")")
            ]
            if len(matched) != 1:
                return {}
            pairs = [item.split("=", 1) for item in split_fields(matched[0])]
            if any(len(pair) != 2 for pair in pairs):
                return {}
            values = dict(pairs)
            return values if len(values) == len(pairs) else {}

        ipv4, transport = block("ipv4"), block(protocol)
        if not all(
            (
                exact_match(
                    ipv4.get("src", ""),
                    source,
                    {"255.255.255.255", "0xffffffff"},
                ),
                exact_match(
                    ipv4.get("dst", ""),
                    target,
                    {"255.255.255.255", "0xffffffff"},
                ),
                exact_match(
                    ipv4.get("proto", ""),
                    "6" if protocol == "tcp" else "17",
                    {"0xff", "255"},
                ),
                exact_match(
                    transport.get("src", ""),
                    str(flow["src_port"]),
                    {"0xffff", "65535"},
                ),
                exact_match(
                    transport.get("dst", ""),
                    str(flow["dst_port"]),
                    {"0xffff", "65535"},
                ),
            )
        ):
            continue
        stats = {}
        for name in ("ufid", "packets", "bytes"):
            values = [
                field.split(":", 1)[1]
                for field in fields
                if field.startswith(name + ":")
            ]
            if len(values) != 1:
                raise ValueError(f"Missing or duplicate OVS flow {name}")
            stats[name] = values[0]
        uid = str(UUID(stats.pop("ufid")))
        if uid in rows or not all(
            re.fullmatch(r"[0-9]+", value) for value in stats.values()
        ):
            raise ValueError("Duplicate UFID or invalid packet/byte counters")
        stable = tuple(field for field in fields if "(" in field)
        rows[uid] = (stable, int(stats["packets"]), int(stats["bytes"]))
    return rows


def growth(before, during, flow):
    """Require both counters to grow on the same UFID and identical match."""
    earlier, later = matching(before, flow), matching(during, flow)
    result = {}
    for uid, (key, packets, octets) in earlier.items():
        if uid not in later:
            continue
        new_key, new_packets, new_octets = later[uid]
        if key == new_key and new_packets > packets and new_octets > octets:
            result[uid] = {
                "packets": new_packets - packets,
                "bytes": new_octets - octets,
            }
    if not result:
        raise ValueError(
            "No stable matching DOCA flow gained packets and bytes"
        )
    return result
