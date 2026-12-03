# Copyright 2026 Canonical Ltd.
# SPDX-License-Identifier: GPL-3.0-only

"""Offline checks for independent OVS traffic endpoint inputs."""

import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import bluefield_ovs_endpoint as endpoint


class EndpointTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "address": "198.51.100.1/30",
            "peer_ip": "198.51.100.2",
            "mtu": 9000,
        }
        self.state = {
            "config": {"management_peer_ip": "192.0.2.10"},
            "network": {
                "addresses": [
                    {
                        "ifname": "oob",
                        "addr_info": [
                            {"local": "192.0.2.1", "prefixlen": 24},
                            {"local": "fe80::1", "prefixlen": 64},
                        ],
                    }
                ]
            },
        }

    def test_valid_inputs_and_point_to_point_leave_state_unchanged(self):
        original = copy.deepcopy(self.state)
        self.assertEqual(
            endpoint.validate(self.config, self.state), self.config
        )
        self.config.update(address="198.51.100.0/31", peer_ip="198.51.100.1")
        endpoint.validate(self.config, self.state)
        self.assertEqual(self.state, original)

    def test_reject_same_remote_or_unusable_endpoints(self):
        for update in (
            {"peer_ip": "198.51.100.1"},
            {"peer_ip": "198.51.101.2"},
            {"peer_ip": "198.51.100.3"},
            {"address": "198.51.100.0/30"},
            {"address": "127.0.0.1/8", "peer_ip": "127.0.0.2"},
            {"address": "169.254.0.1/16", "peer_ip": "169.254.0.2"},
            {"address": "224.0.0.1/24", "peer_ip": "224.0.0.2"},
            {"address": "0.0.0.0/24", "peer_ip": "0.0.0.1"},
        ):
            with self.subTest(update=update), self.assertRaises(ValueError):
                endpoint.validate({**self.config, **update}, self.state)


class EndpointLifecycleTests(unittest.TestCase):
    def setUp(self):
        EndpointTests.setUp(self)
        self.state.update(status="ready")
        self.state["config"]["bridge"] = "bf-test"
        self.link = {
            "ifname": "bf-test",
            "ifindex": 8,
            "mtu": 9000,
            "flags": [],
        }
        self.addresses = []
        self.events = []
        self.saved = []
        self.route = [{"dev": "bf-test", "prefsrc": "198.51.100.1"}]
        self.enterContext(patch.object(endpoint.ovs, "guard"))
        self.enterContext(
            patch.object(endpoint.ovs, "owned", return_value=True)
        )
        self.enterContext(
            patch.object(endpoint.Path, "read_text", return_value="1")
        )
        self.enterContext(
            patch.object(
                endpoint.network,
                "observation",
                return_value=self.state["network"],
            )
        )

    def query(self, *args):
        if "get" in args:
            return self.route
        if "address" in args:
            return [
                {
                    "ifname": "bf-test",
                    "ifindex": 8,
                    "addr_info": copy.deepcopy(self.addresses),
                }
            ]
        return [copy.deepcopy(self.link)]

    def mutate(self, *args):
        self.events.append(args)
        if args[:2] == ("address", "add"):
            self.addresses = [
                {"family": "inet", "local": "198.51.100.1", "prefixlen": 30}
            ]
        elif args[:2] == ("address", "del"):
            self.addresses = []
        else:
            self.link["flags"] = ["UP"] if args[-1] == "up" else []

    def persist(self, state):
        self.saved.append(copy.deepcopy(state))

    def setup_endpoint(self):
        endpoint.setup(
            self.state,
            self.config,
            self.persist,
            query=self.query,
            mutate=self.mutate,
        )

    def restore_endpoint(self):
        endpoint.restore(
            self.state, self.persist, query=self.query, mutate=self.mutate
        )

    def test_address_round_trip_and_retry(self):
        self.setup_endpoint()
        self.assertEqual(self.saved[0]["endpoint"]["status"], "setting-up")
        self.assertEqual(self.state["endpoint"]["status"], "ready")
        self.restore_endpoint()
        self.assertEqual(self.addresses, [])
        self.assertEqual(self.link["flags"], [])
        self.assertTrue(self.state["endpoint"]["restored"])
        self.restore_endpoint()

    def test_wrong_route_restores_address(self):
        self.route = [{"dev": "oob", "prefsrc": "192.0.2.1"}]
        with self.assertRaisesRegex(ValueError, "direct OVS"):
            self.setup_endpoint()
        self.assertTrue(self.state["endpoint"]["restored"])
        self.assertFalse(self.addresses)

    def test_uncertain_address_add_restores(self):
        def mutate(*args):
            self.mutate(*args)
            if args[:2] == ("address", "add"):
                raise InterruptedError("uncertain add")

        with self.assertRaises(InterruptedError):
            endpoint.setup(
                self.state,
                self.config,
                self.persist,
                query=self.query,
                mutate=mutate,
            )
        self.assertTrue(self.state["endpoint"]["restored"])

    def test_foreign_address_or_replacement_blocks_cleanup(self):
        self.setup_endpoint()
        self.addresses[0]["local"] = "198.51.100.2"
        count = len(self.events)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.restore_endpoint()
        self.assertEqual(len(self.events), count)
        self.addresses = []
        self.link["ifindex"] = 99
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            self.restore_endpoint()

    def test_mtu_mismatch_blocks_changes(self):
        self.link["mtu"] = 1500
        with self.assertRaisesRegex(ValueError, "at MTU"):
            self.setup_endpoint()
        self.assertFalse(self.events)

    def test_management_peer_or_existing_subnet_overlap_fails(self):
        self.state["config"]["management_peer_ip"] = "198.51.100.2"
        with self.assertRaisesRegex(ValueError, "management peer"):
            endpoint.validate(self.config, self.state)
        self.state["config"]["management_peer_ip"] = "203.0.113.1"
        self.state["network"]["addresses"][0]["addr_info"].append(
            {"local": "198.51.100.200", "prefixlen": 24}
        )
        with self.assertRaisesRegex(ValueError, "existing addressing"):
            endpoint.validate(self.config, self.state)

    def test_reject_invalid_fields_ipv6_or_mtu(self):
        for update in (
            {"extra": True},
            {"address": "198.51.100.1"},
            {"address": "2001:db8::1/64"},
            {"peer_ip": "2001:db8::2"},
            {"mtu": True},
            {"mtu": "1500"},
            {"mtu": 1279},
            {"mtu": 9217},
        ):
            with self.subTest(update=update), self.assertRaises(ValueError):
                endpoint.validate({**self.config, **update}, self.state)


if __name__ == "__main__":
    unittest.main()
