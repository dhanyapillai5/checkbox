"""Exercise package transaction guards without touching APT or OVS."""

import subprocess
import unittest
from unittest.mock import patch

import bluefield_ovs_coexistence as ovs

BEFORE = {
    "doca-openvswitch-common": "3.3",
    "doca-openvswitch-switch": "3.3",
    "netplan.io": "1.2",
}
PLAN = (
    "Inst openvswitch-common (3.6 Ubuntu [arm64])\n"
    "Inst openvswitch-switch (3.6 Ubuntu [arm64])\n"
    "Conf openvswitch-common (3.6 Ubuntu [arm64])\n"
    "Conf openvswitch-switch (3.6 Ubuntu [arm64])\n"
)
ADDED = {"openvswitch-common": "3.6", "openvswitch-switch": "3.6"}


class InventoryTests(unittest.TestCase):
    def test_uses_apt_names_for_native_multi_arch_packages(self):
        listing = (
            "libxdp1:arm64\tinstalled\t1.4.2\n"
            "libc6:armhf\tinstalled\t2.39\n"
            "openvswitch-switch\tinstalled\t3.3.9\n"
            "removed-package\tconfig-files\t1.0\n"
        )

        def command(*args, **kwargs):
            return "arm64\n" if "--print-architecture" in args else listing

        with patch.object(ovs, "run", side_effect=command):
            self.assertEqual(
                ovs.inventory(),
                {
                    "libxdp1": "1.4.2",
                    "libc6:armhf": "2.39",
                    "openvswitch-switch": "3.3.9",
                },
            )


class CoexistenceTests(unittest.TestCase):
    def execute(
        self, plan=PLAN, after=None, daemon="original", install_error=None
    ):
        def command(*args, **kwargs):
            if "--simulate" in args:
                return plan
            if "-y" in args and install_error:
                raise install_error

        with (
            patch.object(
                ovs,
                "inventory",
                side_effect=[BEFORE, after or (BEFORE | ADDED)],
            ),
            patch.object(
                ovs, "ovs_state", side_effect=[({}, "original"), ({}, daemon)]
            ),
            patch.object(ovs, "run", side_effect=command) as run,
        ):
            self.run_calls = run
            ovs.check()

    def test_installs_the_simulated_versions_and_checks_dependencies_again(
        self,
    ):
        self.execute()
        self.run_calls.assert_any_call(
            *ovs.APT,
            "-y",
            "install",
            "openvswitch-common=3.6",
            "openvswitch-switch=3.6",
            timeout=150,
        )
        self.assertEqual(self.run_calls.call_args.args, ("apt-get", "check"))

    def test_blocks_unsafe_or_missing_install_before_dispatch(self):
        for plan in (
            PLAN + "Remv doca-openvswitch-switch [3.3]\n",
            PLAN + "Inst netplan.io [1.2] (1.3 Ubuntu [arm64])\n",
            PLAN + "Conf doca-openvswitch-switch (3.3 NVIDIA [arm64])\n",
            PLAN + "Inst mlnx-ofed-kernel-modules (3.3 NVIDIA [arm64])\n",
            PLAN.splitlines()[0],
        ):
            with self.subTest(plan=plan), self.assertRaises(ValueError):
                self.execute(plan)
            self.assertFalse(
                any(
                    "-y" in call.args for call in self.run_calls.call_args_list
                )
            )

    def test_rejects_unexpected_delta_and_replaced_daemon(self):
        with self.assertRaisesRegex(ValueError, "package delta"):
            self.execute(after=BEFORE | ADDED | {"netplan.io": "1.3"})
        with self.assertRaisesRegex(ValueError, "daemon"):
            self.execute(daemon="replacement")

    def test_install_failure_is_reported_as_failure(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.execute(
                install_error=subprocess.CalledProcessError(100, "apt-get")
            )

    def test_require_clean_doca_baseline_before_apt(self):
        for packages in (BEFORE | ADDED, {"doca-openvswitch-common": "3.3"}):
            with (
                self.subTest(packages=packages),
                patch.object(ovs, "inventory", return_value=packages),
                patch.object(ovs, "run") as command,
                self.assertRaisesRegex(ValueError, "DOCA OVS baseline"),
            ):
                ovs.check()
            command.assert_not_called()
