"""Exercise the subfunction lifecycle against a simulated mlxdevm and sysfs."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import bluefield_sf_lifecycle as sf

PF = "0000:03:00.0"
CONFIG = {
    "hostname": "dpu",
    "pf_pci": PF,
    "pfnum": 0,
    "sfnum": 88,
    "mac": "02:00:00:00:00:88",
    "sf_address": "192.168.250.1/30",
    "representor_address": "192.168.250.2/30",
}
M = sf.MLXDEVM
PHYSICAL = {
    "pci/0000:03:00.0/65535": {"flavour": "physical", "netdev": "p0"},
}


class FakeSystem:
    """A minimal mlxdevm, devlink, ip and sysfs model for one PF."""

    def __init__(self, root):
        self.root = root
        self.ports = dict(PHYSICAL)
        self.links = ["lo", "p0"]
        self.namespaces = []
        self.addresses = {}
        self.calls = []
        self.mode = "switchdev"
        self.replies = sf.PING_COUNT
        self.fail = None
        self.leave_port = False
        self.initial_driver = sf.CONFIG_DRIVER
        # BlueField DOCA parents the SF netdev to the SF device itself.
        self.netdev_parent = "net"
        self.writes = []
        self.pci = root / "devices/pci0000:00/" / PF
        self.pci.mkdir(parents=True)
        (root / "bus/auxiliary/devices").mkdir(parents=True)
        (root / "class/net").mkdir(parents=True)

    def handle(self):
        return "pci/{}/229409".format(PF)

    def set_driver(self, name):
        link = self.pci / "mlx5_core.sf.4/driver"
        if link.is_symlink():
            link.unlink()
        if name:
            target = self.root / "bus/auxiliary/drivers" / name
            target.mkdir(parents=True, exist_ok=True)
            link.symlink_to(target)

    def write(self, path, text):
        """Model auxiliary driver unbind and bind."""
        self.writes.append((path.parent.name, path.name, text))
        if path.name == "unbind":
            self.set_driver(None)
        elif path.parent.name == sf.SF_DRIVER:
            self.set_driver(sf.SF_DRIVER)
            self.attach()

    def activate(self):
        """Activation creates the auxiliary device and representor only."""
        aux = self.pci / "mlx5_core.sf.4"
        aux.mkdir()
        (aux / "sfnum").write_text("88\n")
        (self.root / "bus/auxiliary/devices/mlx5_core.sf.4").symlink_to(aux)
        row = self.ports[self.handle()]
        row["netdev"] = "pf0sf88"
        row["function"].update(state="active", opstate="detached")
        self.set_driver(self.initial_driver)
        if self.initial_driver == sf.SF_DRIVER:
            self.attach()

    def attach(self):
        """The functional driver creates the SF netdev and attaches."""
        aux = self.pci / "mlx5_core.sf.4"
        (aux / "mlx5_core.eth.4").mkdir()
        (aux / self.netdev_parent / "enp3s0f0s88").mkdir(parents=True)
        for name, port in (("pf0sf88", "pf0sf88"), ("enp3s0f0s88", None)):
            path = self.root / "class/net" / name
            path.mkdir()
            driver = self.root / "drivers/mlx5_core"
            driver.mkdir(parents=True, exist_ok=True)
            (path / "device").mkdir()
            (path / "device/driver").symlink_to(driver)
            (path / "address").write_text(
                self.ports[self.handle()]["function"]["hw_addr"] + "\n"
            )
            if port:
                (path / "phys_port_name").write_text(port + "\n")
            self.links.append(name)
        self.ports[self.handle()]["function"]["opstate"] = "attached"

    def deactivate(self):
        """Detaching the function removes its auxiliary device and netdevs."""
        function = self.ports[self.handle()]["function"]
        aux = self.root / "bus/auxiliary/devices/mlx5_core.sf.4"
        if aux.is_symlink():
            aux.unlink()
        if function.get("opstate") == "attached":
            for name in ("pf0sf88", "enp3s0f0s88"):
                self.links.remove(name)
        function.update(state="inactive", opstate="detached")

    def remove(self):
        if not self.leave_port:
            self.ports.pop(self.handle())

    def __call__(self, *args, timeout=30):
        self.calls.append(args)
        if self.fail and self.fail in args:
            raise subprocess.CalledProcessError(1, args)
        if args[:3] == (M, "-j", "port"):
            return json.dumps({"port": self.ports})
        if args[:4] == ("devlink", "-j", "dev", "eswitch"):
            return json.dumps({"dev": {args[-1]: {"mode": self.mode}}})
        if args[:3] == (M, "port", "add"):
            self.ports[self.handle()] = {
                "flavour": "pcisf",
                "controller": 0,
                "pfnum": int(args[args.index("pfnum") + 1]),
                "sfnum": int(args[args.index("sfnum") + 1]),
                "function": {"hw_addr": "00:00:00:00:00:00"},
            }
            return ""
        if args[:4] == (M, "port", "function", "set"):
            function = self.ports[args[4]]["function"]
            if args[5] == "hw_addr":
                function["hw_addr"] = args[6]
            elif args[6] == "active":
                self.activate()
            else:
                self.deactivate()
            return ""
        if args[:3] == (M, "port", "del"):
            self.remove()
            return ""
        if args[:4] == ("ip", "-j", "netns", "list"):
            return json.dumps([{"name": n} for n in self.namespaces])
        if args[:4] == ("ip", "-j", "link", "show"):
            return json.dumps([{"ifname": n} for n in self.links])
        if args[:4] == ("ip", "-j", "-4", "address"):
            return json.dumps(
                [
                    {"ifname": dev, "addr_info": [{"local": ip}]}
                    for ip, dev in self.addresses.items()
                ]
            )
        if args[:3] == ("ip", "netns", "add"):
            self.namespaces.append(args[3])
            return ""
        if args[:3] == ("ip", "netns", "delete"):
            self.namespaces.remove(args[3])
            return ""
        if args[:3] == ("ip", "address", "add"):
            self.addresses[args[3].split("/")[0]] = args[5]
            return ""
        if "ping" in args:
            return "5 packets transmitted, {} received\n".format(self.replies)
        return ""


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.system = FakeSystem(Path(directory.name))
        hostname = patch.object(sf.socket, "gethostname", return_value="dpu")
        hostname.start()
        self.addCleanup(hostname.stop)

    def check(self, config=CONFIG):
        with patch("builtins.print"):
            return sf.check(
                dict(config),
                command=self.system,
                root=self.system.root,
                sleep=lambda _: None,
                write=self.system.write,
            )

    def test_round_trip_creates_pings_and_restores(self):
        result = self.check()
        self.assertEqual(
            result,
            {
                "pf_pci": PF,
                "pfnum": 0,
                "sfnum": 88,
                "mac": CONFIG["mac"],
                "port": self.system.handle(),
                "auxiliary_device": "mlx5_core.sf.4",
                "netdev": "enp3s0f0s88",
                "representor": "pf0sf88",
                "replies": sf.PING_COUNT,
                "restored": True,
            },
        )
        self.assertEqual(self.system.ports, PHYSICAL)
        self.assertEqual(self.system.namespaces, [])
        moved = ("ip", "link", "set", "dev", "enp3s0f0s88", "netns")
        self.assertIn(moved + (sf.NAMESPACE,), self.system.calls)
        handle = self.system.handle()
        calls = self.system.calls
        # The namespace goes first, then the function detaches before delete.
        self.assertLess(
            calls.index(("ip", "netns", "delete", sf.NAMESPACE)),
            calls.index(
                (
                    M,
                    "port",
                    "function",
                    "set",
                    handle,
                    "state",
                    "inactive",
                )
            ),
        )
        self.assertLess(
            calls.index(
                (
                    M,
                    "port",
                    "function",
                    "set",
                    handle,
                    "state",
                    "inactive",
                )
            ),
            calls.index((M, "port", "del", handle)),
        )
        self.assertEqual(
            self.system.writes,
            [
                (sf.CONFIG_DRIVER, "unbind", "mlx5_core.sf.4"),
                (sf.SF_DRIVER, "bind", "mlx5_core.sf.4"),
            ],
        )

    def test_netdev_under_ethernet_auxiliary_device_is_found(self):
        self.system.netdev_parent = "mlx5_core.eth.4/net"
        self.assertEqual(self.check()["netdev"], "enp3s0f0s88")

    def test_sf_already_on_functional_driver_is_not_rebound(self):
        self.system.initial_driver = sf.SF_DRIVER
        self.assertTrue(self.check()["restored"])
        self.assertEqual(self.system.writes, [])

    def test_unexpected_driver_fails_and_restores(self):
        self.system.initial_driver = "other"
        with self.assertRaisesRegex(ValueError, "Unexpected SF driver"):
            self.check()
        self.assertEqual(self.system.ports, PHYSICAL)
        self.assertEqual(self.system.writes, [])

    def test_unbound_device_times_out_and_restores(self):
        self.system.initial_driver = None
        with self.assertRaisesRegex(ValueError, "did not appear"):
            self.check()
        self.assertEqual(self.system.ports, PHYSICAL)

    def test_legacy_eswitch_or_used_sfnum_is_rejected_without_changes(self):
        self.system.mode = "legacy"
        with self.assertRaisesRegex(ValueError, "switchdev"):
            self.check()
        self.system.mode = "switchdev"
        self.system.ports["pci/{}/1".format(PF)] = {
            "flavour": "pcisf",
            "pfnum": 0,
            "sfnum": 88,
        }
        with self.assertRaisesRegex(ValueError, "already in use"):
            self.check()
        self.assertFalse(
            any(
                call[:3] == (M, "port", "add")
                for call in self.system.calls
            )
        )

    def test_existing_namespace_or_address_is_rejected(self):
        self.system.namespaces.append(sf.NAMESPACE)
        with self.assertRaisesRegex(ValueError, "namespace"):
            self.check()
        self.system.namespaces.clear()
        self.system.addresses["192.168.250.2"] = "eth9"
        with self.assertRaisesRegex(ValueError, "already assigned"):
            self.check()

    def test_lost_ping_still_restores(self):
        self.system.replies = 3
        with self.assertRaisesRegex(ValueError, "lost packets"):
            self.check()
        self.assertEqual(self.system.ports, PHYSICAL)
        self.assertEqual(self.system.namespaces, [])

    def test_failed_activation_removes_the_port(self):
        self.system.fail = "active"
        with self.assertRaises(subprocess.CalledProcessError):
            self.check()
        self.assertEqual(self.system.ports, PHYSICAL)

    def test_port_left_behind_fails_restoration(self):
        self.system.leave_port = True
        with self.assertRaisesRegex(ValueError, "not restored"):
            self.check()

    def test_reject_invalid_configuration(self):
        for update in (
            {"pf_pci": "03:00.0"},
            {"pfnum": 2},
            {"sfnum": 0},
            {"mac": "00:00:00:00:00:88"},
            {"mac": "02:00:00:00:00:8G"},
            {"representor_address": "192.168.250.5/30"},
            {"sf_address": "192.168.250.1/29"},
            {"sf_address": "192.168.250.0/30"},
            {"sf_address": "8.8.8.9/30", "representor_address": "8.8.8.10/30"},
            {"extra": 1},
        ):
            with self.subTest(update=update), self.assertRaises(ValueError):
                sf.validate({**CONFIG, **update})
        self.assertEqual(sf.validate(dict(CONFIG)), CONFIG)


if __name__ == "__main__":
    unittest.main()
