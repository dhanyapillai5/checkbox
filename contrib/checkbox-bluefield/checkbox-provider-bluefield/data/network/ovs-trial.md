# Physical DOCA port OVS checks

- `examples/runtime-ovs.launcher`: bridge/physical-port setup and restoration.
- `examples/runtime-ovs-mtu.launcher`: full-MTU ping on prepared endpoints.
- `examples/runtime-ovs-failover.launcher`: OVS bond recovery under continuous ping.

## Inputs

OVS JSON (`--config`); replace identities and policy with reviewed values:

```json
{
  "hostname": "sandbird",
  "member": {"name": "p0", "mac": "02:00:00:00:00:01", "pci": "0000:03:00.0"},
  "bridge": "bf-ovs-test",
  "policy": {"datapath_type": "netdev", "other_config": {"doca-init": "true"}},
  "management_peer_ip": "192.0.2.10"
}
```

Endpoint JSON (`--endpoint`); reverse addresses on the peer:

```json
{"address": "198.51.100.1/30", "peer_ip": "198.51.100.2", "mtu": 1500}
```

Require an unused, unnumbered, IPv6-disabled physical port, independent OOB/tmfifo
management and an unused test subnet. The physical path must support the MTU;
setup changes only the internal port's MTU request. The new internal port must
be down and unnumbered. Global OVS settings are checked, never changed.

## Run

From the provider's `bin` directory, prepare **both DPUs** using fresh state
paths in private root-owned directories:

```bash
sudo python3 bluefield_ovs_setup.py --config /root/ovs.json --endpoint /root/endpoint.json --state /root/ovs-state.json
```

After both are ready, probe each DPU (or use the MTU launcher with the state path):

```bash
sudo python3 bluefield_ovs_mtu.py --state /root/ovs-state.json
```

Always restore both DPUs, including after failure:

```bash
sudo python3 bluefield_ovs_restore.py --state /root/ovs-state.json
```

The probe requires five full-MTU, no-fragmentation replies and logs JSON evidence.
Setup leaves the path configured; controller termination requires explicit
recovery. Retain state for cleanup retries; never reuse it across reboots or
bypass ownership failures. The round-trip launcher restores immediately and
cannot prepare a traffic session.

Throughput uses the existing four-job `examples/traffic.launcher` while both
endpoints are held. Set the test interface to the OVS bridge, peer IPv4 and
reviewed limits. Supply `INTERFACE_SPEED_OVERRIDE=bridge:Mbps` for the TCP
denominator; the internal port has no physical advertised speed.

For an OVS-managed active-backup bond, replace `member` with two distinct
`members` identity objects and add `bond` (unused name) and `primary` (member
name). Optional `vlan_id` tags the internal access port; physical uplinks carry
the VLAN. Global policy is checked, never changed. The same setup/restore
commands apply. Run the failover launcher with the saved state path and explicit
`BLUEFIELD_FAILOVER_SECONDS` (0.1–30). It disables the active physical member,
requires three fresh replies through the backup within the limit and restores
the member. Saved-state recovery also retries interrupted member restoration.
These are offline-tested helpers; actual OVS/DOCA execution remains unverified.
