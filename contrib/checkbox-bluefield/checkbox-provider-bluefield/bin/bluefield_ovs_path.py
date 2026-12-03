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
