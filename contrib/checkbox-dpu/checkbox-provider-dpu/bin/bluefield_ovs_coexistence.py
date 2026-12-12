#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Install Ubuntu OVS without replacing the deployed DOCA stack."""

from hashlib import file_digest
import json
import os
import re
import subprocess

from dpu_ovs_init import canonical, snapshot

PACKAGE = "openvswitch-switch"
DOCA = {"doca-openvswitch-common", "doca-openvswitch-switch"}
APT = ("apt-get", "--no-install-recommends", "--no-remove", "--no-upgrade")


def run(*args, timeout=30, log_stdout=True):
    result = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=dict(os.environ, LC_ALL="C", DEBIAN_FRONTEND="noninteractive"),
    )
    print("Command: " + " ".join(args), flush=True)
    if log_stdout:
        print(result.stdout, end="", flush=True)
    print(result.stderr, end="", flush=True)
    result.check_returncode()
    return result.stdout


def inventory():
    # ${binary:Package} qualifies Multi-Arch: same packages with the native
    # architecture, but APT simulation does not; use APT's naming.
    native = ":" + run("dpkg", "--print-architecture").strip()
    output = run(
        "dpkg-query",
        "-W",
        "-f=${binary:Package}\t${db:Status-Status}\t${Version}\n",
        log_stdout=False,
    )
    packages = {}
    for line in output.splitlines():
        name, status, version = line.split("\t")
        name = name.removesuffix(native)
        if status == "installed":
            if not version or name in packages:
                raise ValueError("Invalid installed package inventory")
            packages[name] = version
    return packages


def additions(plan, before):
    expected = {}
    configured = set()
    for line in plan.splitlines():
        if line.startswith(("Remv ", "Purg ")):
            raise ValueError("Ubuntu OVS would remove an installed package")
        if line.startswith("Conf "):
            configured.add(line.split()[1])
        if not line.startswith("Inst "):
            continue
        match = re.fullmatch(r"Inst ([\w.+:-]+) \((\S+)(?: .*)?\)", line)
        if not match:
            raise ValueError("APT proposed a replacement or an unknown action")
        name, version = match.groups()
        if name in before or name in expected:
            raise ValueError(f"APT would change installed package {name}")
        if name.startswith(("linux-", "doca-", "mlnx-", "mlxbf-", "libdoca")):
            raise ValueError(
                f"APT would add an unexpected stack package: {name}"
            )
        expected[name] = version
    if configured - expected.keys():
        raise ValueError(
            "APT would configure packages outside the new additions"
        )
    if PACKAGE not in expected:
        raise ValueError(
            "APT did not propose installing Ubuntu openvswitch-switch"
        )
    return expected


def ovs_state():
    run(
        "systemctl",
        "is-active",
        "ovsdb-server.service",
        "ovs-vswitchd.service",
    )
    run("ovs-appctl", "-t", "ovs-vswitchd", "version")
    run("ovs-appctl", "-t", "ovs-vswitchd", "dpif/show")
    state = canonical(snapshot())
    rows = list(state["Open_vSwitch"].values())
    if len(rows) != 1 or rows[0]["other_config"].get("doca-init") != "true":
        raise ValueError(
            "Running OVS does not have DOCA initialization enabled"
        )
    # Compare the active daemon executable before and after installation, not
    # just the client in PATH or the presence of the DOCA packages in dpkg.
    pid = run(
        "systemctl", "show", "-p", "MainPID", "--value", "ovs-vswitchd.service"
    ).strip()
    if not pid.isdecimal() or int(pid) < 2:
        raise ValueError("OVS daemon PID is unavailable")
    with open(f"/proc/{pid}/exe", "rb") as executable:
        checksum = file_digest(executable, "sha256").hexdigest()
    return state, checksum


def check():
    before = inventory()
    if PACKAGE in before or not DOCA <= before.keys():
        raise ValueError(
            "Require a DOCA OVS baseline without Ubuntu openvswitch-switch"
        )
    original_ovs, original_daemon = ovs_state()
    run("apt-get", "check")
    run("apt-get", "-o", "APT::Update::Error-Mode=any", "update", timeout=120)
    plan = run(*APT, "--simulate", "install", PACKAGE)
    expected = additions(plan, before)
    print(
        "Ubuntu OVS planned additions: " + json.dumps(expected, sort_keys=True)
    )
    # Pin every proposed addition. The final inventory still rejects any
    # difference (e.g. a dependency transaction changes between invocations).
    try:
        run(
            *APT,
            "-y",
            "install",
            *(
                f"{name}={version}"
                for name, version in sorted(expected.items())
            ),
            timeout=150,
        )
    finally:
        after = inventory()
        changed = {
            name: after.get(name)
            for name in before
            if before[name] != after.get(name)
        }
        added = {
            name: version
            for name, version in after.items()
            if name not in before
        }
        print(
            "Ubuntu OVS package delta: "
            + json.dumps({"changed": changed, "added": added}, sort_keys=True)
        )
    if changed or added != expected:
        raise ValueError(
            "Installed package delta differs from the reviewed APT plan"
        )
    run("apt-get", "check")
    observed_ovs, observed_daemon = ovs_state()
    if observed_ovs != original_ovs or observed_daemon != original_daemon:
        raise ValueError(
            "Installation changed the original OVS configuration or daemon"
        )
    print(
        "Ubuntu OVS coexistence evidence: "
        + json.dumps(
            {
                "added": added,
                "doca": {name: after[name] for name in sorted(DOCA)},
                "daemon_sha256": observed_daemon,
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    check()
