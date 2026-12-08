#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Create, verify, ping and delete one temporary BlueField subfunction.

The subfunction is added with NVIDIA mlxdevm on a switchdev PF, given the
reviewed MAC and activated. With the DOCA mlx5 driver the new auxiliary
device is first claimed by the configuration driver, so it is rebound to the
functional SF driver. Its SF netdev and representor must then appear. The
SF netdev is moved into a temporary network namespace and pings its own
representor on a private /30. Everything is removed again and
the original devlink ports, interfaces and namespaces must be restored.
"""

import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import time

NAMESPACE = "bf-sf-test"
PING_COUNT = 5
WAIT_SECONDS = 30
EVIDENCE = "BlueField SF lifecycle evidence: "
MLXDEVM = "/opt/mellanox/iproute2/sbin/mlxdevm"
CONFIG_DRIVER = "mlx5_core.sf_cfg"
SF_DRIVER = "mlx5_core.sf"


def validate(config):
    fields = {
        "hostname",
        "pf_pci",
        "pfnum",
        "sfnum",
        "mac",
        "sf_address",
        "representor_address",
    }
    if not isinstance(config, dict) or set(config) != fields:
        raise ValueError("Supply exactly the subfunction configuration fields")
    if not isinstance(config["hostname"], str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9-]*", config["hostname"]
    ):
        raise ValueError("Invalid expected hostname")
    if not isinstance(config["pf_pci"], str) or not re.fullmatch(
        r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", config["pf_pci"]
    ):
        raise ValueError("Invalid PF PCI address")
    if type(config["pfnum"]) is not int or config["pfnum"] not in (0, 1):
        raise ValueError("pfnum must be 0 or 1")
    if type(config["sfnum"]) is not int or not 1 <= config["sfnum"] <= 999:
        raise ValueError("sfnum must be an integer from 1 to 999")
    mac = config["mac"]
    if (
        not isinstance(mac, str)
        or not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac)
        or int(mac[:2], 16) & 0x03 != 0x02
    ):
        raise ValueError(
            "Require a lowercase locally administered unicast MAC"
        )
    pair = []
    for key in ("sf_address", "representor_address"):
        if not isinstance(config[key], str) or "/" not in config[key]:
            raise ValueError("Supply " + key + " as IPv4 address/prefix")
        pair.append(ipaddress.IPv4Interface(config[key]))
    if (
        pair[0].network != pair[1].network
        or pair[0].network.prefixlen != 30
        or pair[0].ip == pair[1].ip
        or not pair[0].network.is_private
        or any(
            value.ip
            in (value.network.network_address, value.network.broadcast_address)
            for value in pair
        )
    ):
        raise ValueError(
            "Require two distinct host addresses in one private /30"
        )
    return config


def run(*args, timeout=30):
    result = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=dict(os.environ, LC_ALL="C"),
    )
    print("Command: " + " ".join(args), flush=True)
    print(result.stdout, end="", flush=True)
    print(result.stderr, end="", flush=True)
    result.check_returncode()
    return result.stdout


def ports(command):
    return json.loads(command(MLXDEVM, "-j", "port", "show"))["port"]


def find_sf(rows, config):
    """Return the devlink handle of the configured SF port, if present."""
    matches = [
        handle
        for handle, row in rows.items()
        if handle.startswith("pci/" + config["pf_pci"] + "/")
        and row.get("flavour") == "pcisf"
        and row.get("pfnum") == config["pfnum"]
        and row.get("sfnum") == config["sfnum"]
    ]
    if len(matches) > 1:
        raise ValueError("Ambiguous subfunction ports")
    return matches[0] if matches else None


def namespaces(command):
    output = command("ip", "-j", "netns", "list").strip()
    return sorted(row["name"] for row in json.loads(output or "[]"))


def interfaces(command):
    return sorted(
        row["ifname"]
        for row in json.loads(command("ip", "-j", "link", "show"))
    )


def addresses(command):
    return {
        entry.get("local")
        for row in json.loads(command("ip", "-j", "-4", "address", "show"))
        for entry in row.get("addr_info", [])
    }


def auxiliary(root):
    path = root / "bus/auxiliary/devices"
    return sorted(p.name for p in path.iterdir()) if path.is_dir() else []


def snapshot(command, root):
    return {
        "ports": sorted(ports(command)),
        "interfaces": interfaces(command),
        "namespaces": namespaces(command),
        "auxiliary": auxiliary(root),
    }


def capture(config, command, root):
    if socket.gethostname().split(".", 1)[0] != config["hostname"]:
        raise ValueError("DPU hostname differs from supplied configuration")
    device = "pci/" + config["pf_pci"]
    eswitch = json.loads(
        command("devlink", "-j", "dev", "eswitch", "show", device)
    )
    if eswitch["dev"][device].get("mode") != "switchdev":
        raise ValueError("The PF eswitch is not in switchdev mode")
    if find_sf(ports(command), config):
        raise ValueError("The configured sfnum is already in use")
    before = snapshot(command, root)
    if NAMESPACE in before["namespaces"]:
        raise ValueError("Temporary namespace already exists")
    used = addresses(command)
    for key in ("sf_address", "representor_address"):
        if str(ipaddress.IPv4Interface(config[key]).ip) in used:
            raise ValueError("Test address already assigned: " + config[key])
    return before


def sf_device(config, root):
    """Return the SF auxiliary device and its netdev, if they exist."""
    matches = []
    for path in (root / "bus/auxiliary/devices").glob("mlx5_core.sf.*"):
        real = path.resolve()
        number = path / "sfnum"
        if (
            real.parent.name == config["pf_pci"]
            and number.is_file()
            and number.read_text().strip() == str(config["sfnum"])
        ):
            matches.append((path.name, real))
    if len(matches) != 1:
        return None, None
    name, real = matches[0]
    # DOCA parents the SF netdev to the SF device; upstream may use the
    # Ethernet auxiliary child instead.
    netdevs = [p.name for p in real.glob("net/*")]
    netdevs += [p.name for p in real.glob("mlx5_core.eth.*/net/*")]
    return name, (netdevs[0] if len(netdevs) == 1 else None)


def driver(device, root):
    link = root / "bus/auxiliary/devices" / device / "driver"
    return link.resolve().name if link.exists() else None


def report(config, handle, command, root):
    """Print the port, auxiliary device and driver state for diagnosis."""
    row = ports(command).get(handle, {})
    device, netdev = sf_device(config, root)
    state = {
        "port": handle,
        "function": row.get("function", {}),
        "representor": row.get("netdev"),
        "auxiliary_device": device,
        "driver": driver(device, root) if device else None,
        "netdev": netdev,
    }
    print("SF state: " + json.dumps(state, sort_keys=True), flush=True)
    return row, device, netdev


def wait_device(config, command, root, sleep):
    for _ in range(WAIT_SECONDS):
        device, _netdev = sf_device(config, root)
        if device and driver(device, root):
            return device
        sleep(1)
    raise ValueError("Subfunction auxiliary device did not appear")


def bind(device, root, write):
    """Move the SF from the configuration driver to the functional driver."""
    current = driver(device, root)
    print("SF driver before bind: {}: {}".format(device, current), flush=True)
    if current == SF_DRIVER:
        return
    if current != CONFIG_DRIVER:
        raise ValueError("Unexpected SF driver: {}".format(current))
    drivers = root / "bus/auxiliary/drivers"
    write(drivers / CONFIG_DRIVER / "unbind", device)
    write(drivers / SF_DRIVER / "bind", device)
    print("SF driver after bind: {}: {}".format(device, driver(device, root)))


def wait_active(config, handle, command, root, sleep):
    for _ in range(WAIT_SECONDS):
        row, device, netdev = report(config, handle, command, root)
        function = row.get("function", {})
        if (
            function.get("state") == "active"
            and function.get("opstate") == "attached"
            and device
            and netdev
            and row.get("netdev")
        ):
            return row, device, netdev
        sleep(1)
    raise ValueError("Subfunction did not become active with a netdev")


def write_sysfs(path, text):
    print("Write: {} > {}".format(text, path), flush=True)
    path.write_text(text)


def verify(config, row, netdev, root):
    representor = row["netdev"]
    expected = "pf{}sf{}".format(config["pfnum"], config["sfnum"])
    net = root / "class/net"
    if (net / representor / "phys_port_name").read_text().strip() != expected:
        raise ValueError("Representor port name differs: " + representor)
    if row["function"].get("hw_addr") != config["mac"]:
        raise ValueError("Subfunction function MAC differs")
    if (net / netdev / "address").read_text().strip() != config["mac"]:
        raise ValueError("Subfunction netdev MAC differs")
    for name in (representor, netdev):
        driver = (net / name / "device/driver").resolve().name
        if not driver.startswith("mlx5_core"):
            raise ValueError("Unexpected driver for " + name + ": " + driver)
    return representor


def ping(config, netdev, representor, command):
    command("ip", "link", "set", "dev", representor, "up")
    command(
        "ip",
        "address",
        "add",
        config["representor_address"],
        "dev",
        representor,
    )
    command("ip", "link", "set", "dev", netdev, "netns", NAMESPACE)
    inside = ("ip", "netns", "exec", NAMESPACE)
    command(
        *inside, "ip", "address", "add", config["sf_address"], "dev", netdev
    )
    command(*inside, "ip", "link", "set", "dev", netdev, "up")
    target = str(ipaddress.IPv4Interface(config["representor_address"]).ip)
    output = command(
        *inside,
        "ping",
        "-c",
        str(PING_COUNT),
        "-W",
        "2",
        "-I",
        netdev,
        target,
        timeout=60,
    )
    received = re.search(r"(\d+) (?:packets )?received", output)
    if not received or int(received.group(1)) != PING_COUNT:
        raise ValueError("Subfunction ping to its representor lost packets")
    return PING_COUNT


def cleanup(config, journal, command):
    """Remove only what this run created, in reverse order."""
    errors = []

    def attempt(*args):
        try:
            command(*args)
        except (OSError, subprocess.SubprocessError) as error:
            errors.append(str(error))

    if journal.get("namespace"):
        attempt("ip", "netns", "delete", NAMESPACE)
    try:
        handle = find_sf(ports(command), config)
    except (
        OSError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
    ) as error:
        return errors + [str(error)]
    if handle:
        if journal.get("representor_address"):
            attempt(
                "ip",
                "address",
                "del",
                config["representor_address"],
                "dev",
                journal["representor"],
            )
        attempt(
            MLXDEVM, "port", "function", "set", handle, "state", "inactive"
        )
        attempt(MLXDEVM, "port", "del", handle)
    return errors


def check(
    config,
    command=run,
    root=Path("/sys"),
    sleep=time.sleep,
    write=write_sysfs,
):
    validate(config)
    before = capture(config, command, root)
    journal = {}
    result = {
        "pf_pci": config["pf_pci"],
        "pfnum": config["pfnum"],
        "sfnum": config["sfnum"],
        "mac": config["mac"],
    }
    try:
        # capture() proved the sfnum unused, so any matching port is ours.
        command(
            MLXDEVM,
            "port",
            "add",
            "pci/" + config["pf_pci"],
            "flavour",
            "pcisf",
            "pfnum",
            str(config["pfnum"]),
            "sfnum",
            str(config["sfnum"]),
        )
        handle = find_sf(ports(command), config)
        if not handle:
            raise ValueError("Added subfunction port not found")
        command(
            MLXDEVM,
            "port",
            "function",
            "set",
            handle,
            "hw_addr",
            config["mac"],
        )
        command(MLXDEVM, "port", "function", "set", handle, "state", "active")
        bind(wait_device(config, command, root, sleep), root, write)
        row, device, netdev = wait_active(config, handle, command, root, sleep)
        representor = verify(config, row, netdev, root)
        journal["representor"] = representor
        result.update(
            port=handle,
            auxiliary_device=device,
            netdev=netdev,
            representor=representor,
        )
        journal["namespace"] = True
        command("ip", "netns", "add", NAMESPACE)
        journal["representor_address"] = True
        result["replies"] = ping(config, netdev, representor, command)
    finally:
        errors = cleanup(config, journal, command)
        for _ in range(WAIT_SECONDS):
            after = snapshot(command, root)
            if after == before:
                break
            sleep(1)
        result["restored"] = not errors and after == before
        print(
            "Restoration: "
            + json.dumps({"restored": result["restored"], "errors": errors}),
            flush=True,
        )
    if not result["restored"]:
        raise ValueError(
            "Original devlink ports, interfaces or namespaces not restored"
        )
    print(EVIDENCE + json.dumps(result, sort_keys=True), flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    args = parser.parse_args()

    def interrupted(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    try:
        if os.geteuid() != 0:
            raise ValueError("Subfunction lifecycle requires root")
        if not os.access(MLXDEVM, os.X_OK):
            raise ValueError("NVIDIA mlxdevm not found: " + MLXDEVM)
        check(json.loads(args.config.read_text()))
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as error:
        print("FAIL: " + str(error), file=sys.stderr)
        return 1
    print("PASS: subfunction created, reached and removed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
