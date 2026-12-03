# Physical DOCA port OVS check

Use `examples/runtime-ovs.launcher` with an absolute per-DPU JSON configuration
path. It creates a temporary bridge and physical `type=doca` port, verifies
initialization, then removes them and compares original OVS/network state.
This check sends no traffic.

Example configuration (replace identities, management peer and policy with
reviewed values for the installed stack):

```json
{
  "hostname": "sandbird",
  "member": {
    "name": "p0",
    "mac": "02:00:00:00:00:01",
    "pci": "0000:03:00.0"
  },
  "bridge": "bf-ovs-test",
  "policy": {
    "datapath_type": "netdev",
    "other_config": {"doca-init": "true"}
  },
  "management_peer_ip": "192.0.2.10"
}
```

The physical port must be unused, unnumbered and IPv6-disabled. Management must
use a separately discovered OOB or tmfifo interface. Global OVS settings are
checked against the supplied policy, never changed.

State and restoration evidence are saved in the Checkbox session share as
`bluefield-ovs-state.json`. Cleanup is attempted on failure and interruption.
After a forced kill or failed restoration, inspect saved state and live objects
before retrying; retain the state file for ownership-checked recovery using
`bluefield_ovs_runtime.restore` under the same state-file lock. Do not remove
objects whose ownership or configuration has changed.
