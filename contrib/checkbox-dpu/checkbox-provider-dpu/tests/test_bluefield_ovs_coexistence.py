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
FILES = {
    "ovs-vswitchd": {
        "path": "/usr/sbin/ovs-vswitchd",
        "sha256": "original",
        "owner": "doca-openvswitch-switch",
        "unit": "/usr/lib/systemd/system/ovs-vswitchd.service",
        "unit_owner": "doca-openvswitch-switch",
    }
}
TAKEN = {"ovs-vswitchd": FILES["ovs-vswitchd"] | {"sha256": "ubuntu"}}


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
        self,
        plan=PLAN,
        after=None,
        daemon="original",
        install_error=None,
        files=FILES,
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
            patch.object(ovs, "daemon_files", side_effect=[FILES, files]),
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

    def test_rejects_daemon_files_replaced_on_disk(self):
        with self.assertRaisesRegex(ValueError, "replaced DOCA OVS files"):
            self.execute(files=TAKEN)


def dpkg(outputs):
    """Fake run() for dpkg-query -S: missing paths exit non-zero."""

    def command(*args, **kwargs):
        if args[-1] not in outputs:
            raise subprocess.CalledProcessError(1, args)
        return outputs[args[-1]]

    return command


class OwnerTests(unittest.TestCase):
    def test_returns_the_single_owner(self):
        output = "doca-openvswitch-switch: /usr/sbin/ovs-vswitchd\n"
        with patch.object(
            ovs, "run", dpkg({"/usr/sbin/ovs-vswitchd": output})
        ):
            self.assertEqual(
                ovs.owner("/usr/sbin/ovs-vswitchd"), "doca-openvswitch-switch"
            )

    def test_falls_back_to_the_pre_usrmerge_path(self):
        output = "doca-openvswitch-switch:arm64: /lib/systemd/system/x\n"
        with patch.object(ovs, "run", dpkg({"/lib/systemd/system/x": output})):
            self.assertEqual(
                ovs.owner("/usr/lib/systemd/system/x"),
                "doca-openvswitch-switch",
            )

    def test_ignores_diversions(self):
        output = (
            "diversion by doca-openvswitch-switch from: /usr/sbin/x\n"
            "openvswitch-switch: /usr/sbin/x\n"
        )
        with patch.object(ovs, "run", dpkg({"/usr/sbin/x": output})):
            self.assertEqual(ovs.owner("/usr/sbin/x"), "openvswitch-switch")

    def test_rejects_shared_or_missing_ownership(self):
        shared = "doca-openvswitch-switch, openvswitch-switch: /usr/sbin/x\n"
        for outputs in ({"/usr/sbin/x": shared}, {}):
            with (
                self.subTest(outputs=outputs),
                patch.object(ovs, "run", dpkg(outputs)),
                self.assertRaises(ValueError),
            ):
                ovs.owner("/usr/sbin/x")


class DaemonFilesTests(unittest.TestCase):
    def files(self, disk="same", target=None, owners=None):
        owners = owners or {}

        def command(*args, **kwargs):
            unit = args[-1]
            if "MainPID" in args:
                return "101\n" if unit == "ovsdb-server.service" else "202\n"
            return f"/usr/lib/systemd/system/{unit}\n"

        def digest(path):
            return "same" if path.startswith("/proc/") else disk

        def readlink(path):
            name = "ovsdb-server" if "/101/" in path else "ovs-vswitchd"
            return target or f"/usr/sbin/{name}"

        with (
            patch.object(ovs, "run", side_effect=command),
            patch.object(ovs, "digest", side_effect=digest),
            patch.object(ovs.os, "readlink", side_effect=readlink),
            patch.object(
                ovs,
                "owner",
                side_effect=lambda path: owners.get(
                    path, "doca-openvswitch-switch"
                ),
            ),
        ):
            return ovs.daemon_files()

    def test_binds_running_daemons_to_doca_owned_files(self):
        files = self.files()
        self.assertEqual(set(files), {"ovsdb-server", "ovs-vswitchd"})
        self.assertEqual(
            files["ovs-vswitchd"],
            {
                "path": "/usr/sbin/ovs-vswitchd",
                "sha256": "same",
                "owner": "doca-openvswitch-switch",
                "unit": "/usr/lib/systemd/system/ovs-vswitchd.service",
                "unit_owner": "doca-openvswitch-switch",
            },
        )

    def test_rejects_a_daemon_a_restart_would_not_load(self):
        with self.assertRaisesRegex(ValueError, "differs from the running"):
            self.files(disk="ubuntu")
        with self.assertRaisesRegex(ValueError, "replaced on disk"):
            self.files(target="/usr/sbin/ovs-vswitchd (deleted)")

    def test_rejects_files_or_units_owned_outside_doca(self):
        for path in (
            "/usr/sbin/ovs-vswitchd",
            "/usr/lib/systemd/system/ovsdb-server.service",
        ):
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(ValueError, "openvswitch-switch"),
            ):
                self.files(owners={path: "openvswitch-switch"})


class VerifyTests(unittest.TestCase):
    def verify(self, packages=BEFORE, datapath="netdev", checksum="original"):
        config = {"doca-init": "true", "default-datapath-type": datapath}
        state = {"Open_vSwitch": {"uuid": {"other_config": config}}}
        with (
            patch.object(ovs, "inventory", return_value=packages),
            patch.object(ovs, "ovs_state", return_value=(state, checksum)),
            patch.object(ovs, "daemon_files", return_value=FILES),
            patch("builtins.print") as output,
        ):
            ovs.verify()
        return output.call_args.args[0]

    def test_reports_doca_active_after_ubuntu_install(self):
        evidence = self.verify(BEFORE | ADDED)
        self.assertIn("DOCA OVS active evidence", evidence)
        self.assertIn('"ubuntu_openvswitch_switch": "3.6"', evidence)

    def test_rejects_missing_doca_packages_or_policy(self):
        for kwargs, message in (
            ({"packages": {"openvswitch-switch": "3.6"}}, "not installed"),
            ({"datapath": "system"}, "netdev"),
            ({"checksum": "other"}, "changed during"),
        ):
            with (
                self.subTest(kwargs=kwargs),
                self.assertRaisesRegex(ValueError, message),
            ):
                self.verify(**kwargs)


class MainTests(unittest.TestCase):
    def test_dispatches_the_selected_action(self):
        for action in ("install", "verify"):
            with (
                self.subTest(action=action),
                patch.object(ovs, "check") as check,
                patch.object(ovs, "verify") as verify,
            ):
                ovs.main([action])
            self.assertEqual(check.called, action == "install")
            self.assertEqual(verify.called, action == "verify")

    def test_requires_an_action(self):
        with (
            patch("sys.stderr"),
            self.assertRaises(SystemExit),
        ):
            ovs.main([])
