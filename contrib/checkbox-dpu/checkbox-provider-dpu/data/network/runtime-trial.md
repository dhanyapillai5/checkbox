# Runtime network trial: capture, setup and restoration

Capture the original network state, then create and restore a temporary
active-backup bond/VLAN using the supplied MTU and IPv4 settings.

## Configuration

Example settings (replace with values for the test device and network):

```json
{
  "hostname": "sandbird",
  "members": [
    {"name": "p0", "mac": "02:00:00:00:00:01", "pci": "0000:03:00.0"},
    {"name": "p1", "mac": "02:00:00:00:00:02", "pci": "0000:03:00.1"}
  ],
  "primary": "p0",
  "bond_interface": "bf-test-bond",
  "vlan_interface": "bf-test-vlan",
  "vlan_id": 200,
  "mtu": 9000,
  "address": "198.51.100.1/30",
  "management_peer_ip": "10.241.0.10"
}
```

## Prerequisites

- Confirm switch VLAN allowance and a route to `management_peer_ip` (the
  controller's address) through independent OOB or tmfifo management.
- Use unused physical mlx5 members with matching MAC/PCI, no addresses and
  IPv6 already disabled (`disable_ipv6=1`). Temporary names must be unused;
  the test subnet must not overlap existing interface subnets.
- Run as root with a new state path in a trusted directory. Capture creates a
  private state file; setup/restore require the same host and boot.

## Setup

For a Checkbox configuration-only check, set `BLUEFIELD_RUNTIME_CONFIG` in
[`runtime-network.launcher`](../../../examples/runtime-network.launcher) to
the absolute JSON path and run the launcher. The job performs capture, setup
and restoration together; it attempts cleanup even if setup fails. State is
retained as `bluefield-runtime-state.json` in the Checkbox session share.
An existing state file blocks reruns; inspect it before retrying.

```bash
checkbox-cli launcher /path/to/runtime-network.launcher
```

For controller-managed setup and later restoration, use the helpers directly.
Capture the original state, then apply the temporary configuration:

```bash
python3 bin/bluefield_network_trial.py --config /path/to/config.json --state /path/to/new-state.json
```

```bash
python3 bin/bluefield_network_runtime.py setup --state /path/to/new-state.json
```

`ready` confirms configuration only; it does not test traffic or failover.

The separate `bluefield/network/runtime-mtu` job checks five full-MTU IPv4
probes without fragmentation or loss. Prepare both DPUs first and supply
`BLUEFIELD_RUNTIME_STATE` and `BLUEFIELD_RUNTIME_PEER_IP` in
[`runtime-mtu.launcher`](../../../examples/runtime-mtu.launcher).
The job checks runtime ownership and the test route;
the controller remains responsible for restoration.

For timed bond failover, use
[`runtime-failover.launcher`](../../../examples/runtime-failover.launcher) with
the same state/peer inputs and `BLUEFIELD_FAILOVER_SECONDS` (0.1–30 seconds).
Recovery means three consecutive replies through the backup, measured from
dispatching active-member down; probes run every 100 ms. The job restores that
member and checks full-MTU delivery again. The controller must still restore
the complete network. This tests DPU admin-down failover, not switch/cable loss.

## Cleanup

Remove the temporary bond/VLAN and restore the captured member settings:

```bash
python3 bin/bluefield_network_runtime.py restore --state /path/to/new-state.json
```

Restore compares network configuration with the capture and records
`restored: true` on success.

Setup errors attempt restoration and return failure. After interruption, run
restore explicitly with the same state file; failed restoration can be retried.
Inspect the retained status and errors if ownership or configuration has changed.
Cleanup uses interface indices recorded in the state. If creation is interrupted
before its index is saved, inspect that interface manually before cleanup.
