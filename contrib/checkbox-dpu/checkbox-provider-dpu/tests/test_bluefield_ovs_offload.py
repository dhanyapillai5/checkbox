"""Require DOCA counter growth for the exact test flow."""

import unittest

from bluefield_ovs_offload import growth

FLOW = {
    "protocol": "tcp",
    "src": "192.0.2.1",
    "dst": "192.0.2.2",
    "src_port": 42000,
    "dst_port": 5201,
    "ingress": "pf0hpf",
    "egress": "p0",
}
UFID = "11111111-1111-4111-9111-111111111111"


def dump(packets, octets):
    return (
        f"ufid:{UFID}, recirc_id(0), in_port(pf0hpf), "
        "ipv4(src=192.0.2.1/255.255.255.255,dst=192.0.2.2,proto=6/0xff), "
        "tcp(src=42000/0xffff,dst=5201), "
        f"packets:{packets}, bytes:{octets}, used:0.1s, "
        "offloaded:yes, dp:doca, actions:p0\n"
    )


class OffloadTests(unittest.TestCase):
    def test_growth_matches_stable_exact_tcp_flow(self):
        self.assertEqual(
            growth(dump(20, 2000), dump(30, 3200), FLOW),
            {UFID: {"packets": 10, "bytes": 1200}},
        )

    def test_matches_udp_with_explicit_protocol_and_direction(self):
        before, during = (
            dump(packets, octets)
            .replace("proto=6/0xff", "proto=17/255")
            .replace("tcp(", "udp(")
            for packets, octets in ((20, 2000), (30, 3200))
        )
        self.assertEqual(
            growth(before, during, FLOW | {"protocol": "udp"}),
            {UFID: {"packets": 10, "bytes": 1200}},
        )

    def test_software_wildcard_wrong_direction_and_drop_do_not_count(self):
        for old, new in (
            ("dp:doca", "dp:ovs"),
            ("offloaded:yes", "offloaded:no"),
            ("255.255.255.255", "0.0.0.0"),
            ("6/0xff", "6/0"),
            ("42000/0xffff", "42000/0"),
            ("dst=5201", "dst=5202"),
            ("in_port(pf0hpf)", "in_port(p1)"),
            ("actions:p0", "actions:drop"),
        ):
            with self.subTest(field=old), self.assertRaisesRegex(
                ValueError, "No stable"
            ):
                growth(
                    dump(20, 2000).replace(old, new),
                    dump(30, 3200).replace(old, new),
                    FLOW,
                )

    def test_cannot_splice_two_ufids_or_count_a_reset(self):
        for after in (
            dump(30, 3200).replace(
                UFID, "22222222-2222-4222-9222-222222222222"
            ),
            dump(19, 3200),
            dump(30, 2000),
            dump(30, 3200).replace("recirc_id(0)", "recirc_id(1)"),
        ):
            with self.subTest(after=after), self.assertRaisesRegex(
                ValueError, "No stable"
            ):
                growth(dump(20, 2000), after, FLOW)
