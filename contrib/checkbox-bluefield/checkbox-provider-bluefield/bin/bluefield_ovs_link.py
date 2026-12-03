#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Journal and restore MTU requests on a temporary OVS internal interface.

The caller holds the saved-state lock and restores endpoint addressing first.
This changes only the internal interface, not physical port MTU configuration.
"""

from pathlib import Path

import bluefield_network_trial as trial
import bluefield_ovs_init as ovs
import bluefield_ovs_runtime as runtime


def observe(state, net, query):
    runtime.guard(state, net, query)
    if not runtime.owned(state):
        raise ValueError("MTU change requires the owned OVS bridge")
    name = state["config"]["bridge"]
    row = ovs.rows("Interface", "name,_uuid,mtu_request,mtu,error").get(name)
    if row is None:
        raise ValueError("OVS internal interface missing")
    return row


def write(name, request):
    if request == []:
        ovs.query("clear", "Interface", name, "mtu_request")
    else:
        ovs.query("set", "Interface", name, "mtu_request=" + str(request))


def restore(state, persist, net=Path("/sys/class/net"), query=trial.collect):
    journal = state["ovs_mtu"]
    journal.update(status="restoring", restored=False)
    persist(state)
    try:
        if (
            "endpoint" in state
            and state["endpoint"].get("restored") is not True
        ):
            raise ValueError("Restore endpoint addressing before OVS MTU")
        row = observe(state, net, query)
        if row["_uuid"] != journal["interface_uuid"] or row[
            "mtu_request"
        ] not in (journal["original_request"], journal["requested_mtu"]):
            raise ValueError("OVS MTU ownership/configuration changed")
        write(state["config"]["bridge"], journal["original_request"])
        row = observe(state, net, query)
        if (
            row["_uuid"] != journal["interface_uuid"]
            or row["mtu_request"] != journal["original_request"]
            or row["mtu"] != journal["original_mtu"]
            or row["error"] not in ([], "")
        ):
            raise ValueError("Original OVS internal MTU not restored")
        journal.update(status="restored", restored=True)
        persist(state)
    except BaseException as error:
        journal.update(
            status="restore-failed", restored=False, error=str(error)
        )
        persist(state)
        raise


def setup(
    state, mtu, persist, net=Path("/sys/class/net"), query=trial.collect
):
    if (
        type(mtu) is not int
        or not 1280 <= mtu <= 9216
        or state["status"] != "ready"
        or state.get("restored") is not False
        or "ovs_mtu" in state
        or "endpoint" in state
    ):
        raise ValueError(
            "Require ready OVS state and MTU 1280–9216 before endpoint"
        )
    row = observe(state, net, query)
    if (
        type(row["mtu"]) is not int
        or row["mtu"] <= 0
        or row["error"] not in ([], "")
        or not (
            row["mtu_request"] == []
            or type(row["mtu_request"]) is int
            and row["mtu_request"] > 0
        )
    ):
        raise ValueError("Invalid original OVS MTU observation")
    state["ovs_mtu"] = {
        "interface_uuid": row["_uuid"],
        "original_request": row["mtu_request"],
        "original_mtu": row["mtu"],
        "requested_mtu": mtu,
        "status": "setting-up",
        "restored": False,
    }
    persist(state)
    try:
        write(state["config"]["bridge"], mtu)
        current = observe(state, net, query)
        if (
            current["_uuid"] != row["_uuid"]
            or current["mtu_request"] != mtu
            or current["mtu"] != mtu
            or current["error"] not in ([], "")
        ):
            raise ValueError("Requested OVS internal MTU did not initialize")
        state["ovs_mtu"].update(status="ready", observation=current)
        persist(state)
    except BaseException:
        restore(state, persist, net, query)
        raise
