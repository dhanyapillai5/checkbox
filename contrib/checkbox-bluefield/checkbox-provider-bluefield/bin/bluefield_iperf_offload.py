#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Optionally collect DOCA flow evidence during a BlueField iperf3 job."""

import argparse
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

from bluefield_ovs_offload_capture import capture


def flow_for(config, job, target):
    protocol, direction = job.split("-")
    client, server = str(IPv4Address(config["client_ip"])), str(
        IPv4Address(target)
    )
    if client == server:
        raise ValueError("Offload requires distinct client and server IPv4s")
    path = config[direction]
    if set(path) != {"ingress", "egress"} or path["ingress"] == path["egress"]:
        raise ValueError("Supply distinct ingress and egress datapath ports")
    port = config["client_ports"][job]
    ports = config["client_ports"]
    if (
        set(ports)
        != {"tcp-forward", "tcp-reverse", "udp-forward", "udp-reverse"}
        or any(
            type(value) is not int
            or not 1024 <= value <= 65535
            or value == 5201
            for value in ports.values()
        )
        or len(set(ports.values())) != 4
    ):
        raise ValueError("Supply four distinct iperf3 client data ports")
    if direction == "forward":
        src, dst, src_port, dst_port = client, server, port, 5201
    else:
        src, dst, src_port, dst_port = server, client, 5201, port
    return {
        "protocol": protocol,
        "src": src,
        "dst": dst,
        "src_port": src_port,
        "dst_port": dst_port,
        **path,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "job",
        choices=("tcp-forward", "tcp-reverse", "udp-forward", "udp-reverse"),
    )
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        parser.error("Supply the existing iperf3 test command")
    config_path = os.environ.get("BLUEFIELD_IPERF_OFFLOAD_CONFIG")
    if not config_path:
        os.execv(command[0], command)
    config = json.loads(Path(config_path).read_text())
    flow = flow_for(config, args.job, os.environ["TEST_TARGET_IPERF"])
    port = config["client_ports"][args.job]
    budget = min(int(os.environ["IPERF_RUNTIME"]) + 25, 14400)

    def interrupted(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    try:
        result = capture(
            command + ["--client-port", str(port)],
            flow,
            budget,
            report_only=True,
        )
    except subprocess.CalledProcessError as error:
        return (
            error.returncode
            if error.returncode >= 0
            else 128 - error.returncode
        )
    print(
        "DOCA offload evidence: " + json.dumps(result, sort_keys=True),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
