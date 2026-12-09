#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Hold a temporary physical DOCA OVS endpoint for controller-owned traffic.

The caller holds the saved-state lock and supplies atomic persistence. Both
endpoints must be ready before starting traffic. This helper sends no traffic.
"""

from contextlib import contextmanager, ExitStack
from pathlib import Path

import bluefield_network_runtime as network
import bluefield_network_trial as trial
import bluefield_ovs_endpoint as endpoint
import bluefield_ovs_ipv6 as ipv6
import bluefield_ovs_link as link
import bluefield_ovs_runtime as runtime


def setup(
    state,
    endpoint_config,
    persist,
    net=Path("/sys/class/net"),
    query=trial.collect,
    mutate=network.change,
):
    """Set up a captured endpoint and leave it ready for subsequent traffic.

    The caller persists capture before invoking this function and retains the
    state for a later explicit restore. No controller process needs to stay up.
    """
    endpoint.validate(endpoint_config, state)
    if state["status"] != "captured" or any(
        key in state for key in ("endpoint", "ovs_ipv6", "ovs_mtu")
    ):
        raise ValueError("Path setup requires unused captured OVS state")
    state["path_setup"] = {"status": "setting-up"}
    persist(state)
    try:
        runtime.setup(state, persist, net, query)
        ipv6.setup(state, persist, net, query)
        link.setup(state, endpoint_config["mtu"], persist, net, query)
        endpoint.setup(state, endpoint_config, persist, net, query, mutate)
        if (
            state["status"] != "ready"
            or state.get("restored") is not False
            or any(
                state[key].get("status") != "ready"
                or state[key].get("restored") is not False
                for key in ("endpoint", "ovs_ipv6", "ovs_mtu")
            )
        ):
            raise ValueError("Missing ready OVS path evidence")
        state["path_setup"] = {"status": "ready"}
        persist(state)
    except BaseException as error:
        state["path_setup"] = {"status": "failed", "error": str(error)}
        persist(state)
        if state["status"] != "captured":
            restore(state, persist, net, query, mutate)
        raise


def restore(
    state,
    persist,
    net=Path("/sys/class/net"),
    query=trial.collect,
    mutate=network.change,
):
    """Resume recorded cleanup; preserve lower layers if a dependency fails.

    A successfully removed bridge has no remaining internal interfaces. In that
    case verify its restoration rather than trying to restore deleted links.
    """
    if state["status"] == "restored" and state.get("restored") is True:
        runtime.restore(state, persist, net, query)
        if state.get("restored") is not True or state["status"] != "restored":
            raise ValueError("Missing OVS bridge restoration evidence")
        state["path_restoration"] = {"status": "restored", "restored": True}
        persist(state)
        return
    state["path_restoration"] = {"status": "restoring", "restored": False}
    persist(state)
    try:
        fault = state.get("failover", {})
        if (
            fault.get("member_restored") is False
            and fault.get("status") != "starting"
        ):
            runtime.guard(state, net, query)
            if not runtime.owned(state) or fault.get("member") not in {
                m["name"] for m in runtime.physicals(state["config"])
            }:
                raise ValueError(
                    "Cannot recover an unowned faulted OVS member"
                )
            mutate("link", "set", "dev", fault["member"], "up")
            links = query("-d", "-j", "link", "show")
            if not any(
                r["ifname"] == fault["member"] and "UP" in r["flags"]
                for r in links
            ):
                raise ValueError("Faulted OVS member recovery unconfirmed")
            fault["member_restored"] = True
            persist(state)
        for key, action, extra in (
            ("endpoint", endpoint.restore, (mutate,)),
            ("ovs_mtu", link.restore, ()),
            ("ovs_ipv6", ipv6.restore, ()),
        ):
            if key not in state or state[key].get("restored") is True:
                continue
            action(state, persist, net, query, *extra)
            if (
                state[key].get("restored") is not True
                or state[key].get("status") != "restored"
            ):
                raise ValueError("Missing restoration evidence for " + key)
        runtime.restore(state, persist, net, query)
        if state.get("restored") is not True or state["status"] != "restored":
            raise ValueError("Missing OVS bridge restoration evidence")
        state["path_restoration"] = {"status": "restored", "restored": True}
        persist(state)
    except BaseException as error:
        state["path_restoration"] = {
            "status": "restore-failed",
            "restored": False,
            "error": str(error),
        }
        persist(state)
        raise


@contextmanager
def configured(
    config,
    endpoint_config,
    persist,
    net=Path("/sys/class/net"),
    query=trial.collect,
    mutate=network.change,
):
    """Yield ready endpoint state and attempt each registered cleanup."""
    state = runtime.capture(config, net, query)
    endpoint.validate(endpoint_config, state)
    persist(state)
    with ExitStack() as cleanup:
        # Each setup helper restores its own uncertain changes on failure.
        # Register successful layers immediately so later failures unwind them.
        runtime.setup(state, persist, net, query)
        cleanup.callback(runtime.restore, state, persist, net, query)
        ipv6.setup(state, persist, net, query)
        cleanup.callback(ipv6.restore, state, persist, net, query)
        link.setup(state, endpoint_config["mtu"], persist, net, query)
        cleanup.callback(link.restore, state, persist, net, query)
        endpoint.setup(state, endpoint_config, persist, net, query, mutate)
        cleanup.callback(endpoint.restore, state, persist, net, query, mutate)
        yield state
