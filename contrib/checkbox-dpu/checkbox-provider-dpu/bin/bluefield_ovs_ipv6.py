#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Preserve IPv6 enablement on a down, unnumbered test-owned OVS port.

The caller holds the saved-state lock and restores endpoint addressing first.
"""

from pathlib import Path

import bluefield_network_trial as trial
import bluefield_ovs_endpoint as endpoint


def setting(state):
    return Path(
        "/proc/sys/net/ipv6/conf", state["config"]["bridge"], "disable_ipv6"
    )


def observe(state, net, query):
    link, addresses = endpoint.observe(state, net, query)
    if addresses or "UP" in link["flags"]:
        raise ValueError("Require a down, unnumbered OVS internal port")
    value = setting(state).read_text().strip()
    if value not in ("0", "1"):
        raise ValueError("Invalid internal port IPv6 setting")
    return link["ifindex"], value


def restore(state, persist, net=Path("/sys/class/net"), query=trial.collect):
    journal = state["ovs_ipv6"]
    journal.update(status="restoring", restored=False)
    persist(state)
    try:
        if (
            "endpoint" in state
            and state["endpoint"].get("restored") is not True
        ):
            raise ValueError("Restore endpoint addressing before IPv6")
        index, value = observe(state, net, query)
        if index != journal["ifindex"] or value not in (
            journal["original"],
            "1",
        ):
            raise ValueError("Internal port identity or IPv6 setting changed")
        setting(state).write_text(journal["original"] + "\n")
        if observe(state, net, query) != (index, journal["original"]):
            raise ValueError("Original IPv6 setting not restored")
        journal.update(status="restored", restored=True)
        persist(state)
    except BaseException as error:
        journal.update(
            status="restore-failed", restored=False, error=str(error)
        )
        persist(state)
        raise


def setup(state, persist, net=Path("/sys/class/net"), query=trial.collect):
    if (
        state["status"] != "ready"
        or state.get("restored") is not False
        or "ovs_ipv6" in state
        or "endpoint" in state
    ):
        raise ValueError(
            "Require unused ready OVS state before endpoint setup"
        )
    index, original = observe(state, net, query)
    state["ovs_ipv6"] = {
        "ifindex": index,
        "original": original,
        "status": "setting-up",
        "restored": False,
    }
    persist(state)
    try:
        setting(state).write_text("1\n")
        if observe(state, net, query) != (index, "1"):
            raise ValueError("Internal port IPv6 disablement not verified")
        state["ovs_ipv6"].update(status="ready")
        persist(state)
    except BaseException:
        restore(state, persist, net, query)
        raise
