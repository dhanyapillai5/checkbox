# Runtime network trial: original-state capture

`bin/bluefield_network_trial.py` currently validates supplied per-device settings
and captures the original network state. It does not create a bond or VLAN yet.
The same inputs can come from an image-release or kernel-regression controller.

Example settings (illustrative, not lab defaults):

```json
{
  "hostname": "sandbird",
  "token": "12345678-1234-1234-1234-123456789abc",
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

`management_peer_ip` is the controller's address reachable through independent
management, not the DPU's own address. Capture requires a route to that peer via
driver-discovered OOB or tmfifo, physical mlx5 members with matching MAC/PCI,
no existing master/upper interfaces, unused temporary names and a test subnet
separate from existing IPv4 interface subnets. The caller supplies a unique run
UUID and a new state path in a trusted directory.

```bash
python3 bin/bluefield_network_trial.py --config /path/to/config.json --state /path/to/new-state.json
```

The state file is created exclusively with mode 0600. It retains the settings,
boot/kernel identity, links, addresses, IPv4/IPv6 routes and policy rules. Failed
capture cannot authorise later setup. Runtime setup/verification/restoration,
traffic, failover and selectable Checkbox jobs remain subsequent slices. Capture
alone is not an F03 or kernel-regression test pass.
