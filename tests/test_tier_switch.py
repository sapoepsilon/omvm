#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""`omvm tier NAME T` / `omvm virt NAME --tier T` with stubbed host tools.

- VMDIR/apple_services (the VM's tier) changes only once `virsh define`
  succeeded: a failed switch leaves the VM in its old tier, in both directions,
  and the next plain `omvm virt` defines it in that old tier.
- `omvm tier` keeps the VM's vCPUs and RAM (not the environment's or the host
  default); so does a plain `omvm virt NAME` redefine.
- `omvm tier` on a running or paused VM: watchdog off, guest shut down,
  redefined, started again, watchdog back on. Already in that tier: nothing
  happens. A redefine that would fail (`omvm virt --check`) stops it before the
  guest is shut down.
- OMVM_TIER only picks the tier of a new VM (no disk), not of one whose
  definition `omvm virt rm` removed.
"""
from pathlib import Path
import re
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import omvm_harness as hz  # noqa: E402


class TierSwitchTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.h = hz.OmvmEnv(Path(td.name), board=hz.J314C)
        self.flag = self.h.vmdir("vm1") / "apple_services"

    def omvm(self, *args, **env):
        return self.h.run(*args, OMVM_FAIRPLAY="0", **env)

    def define(self, *extra, **env):
        r = self.omvm("virt", "vm1", hz.BUNDLE, "--mode", "remote", *extra, **env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_failed_switch_to_apple_services_keeps_basic(self):
        self.define()
        self.assertFalse(self.flag.exists())
        self.h.define_fails.touch()
        r = self.omvm("tier", "vm1", "apple-services")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("its definition is unchanged", r.stderr)
        self.assertFalse(self.flag.exists())
        self.h.define_fails.unlink()
        r = self.omvm("virt", "vm1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("identity=on", self.h.domain_xml("vm1"))
        self.assertFalse(self.flag.exists())

    def test_failed_switch_to_basic_keeps_apple_services(self):
        self.define("--tier", "apple-services")
        self.assertTrue(self.flag.exists())
        self.assertIn("identity=on", self.h.domain_xml("vm1"))
        self.h.define_fails.touch()
        r = self.omvm("tier", "vm1", "basic")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue(self.flag.exists())
        self.h.define_fails.unlink()
        r = self.omvm("virt", "vm1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("identity=on", self.h.domain_xml("vm1"))

    def test_a_successful_switch_moves_the_flag(self):
        self.define()
        r = self.omvm("tier", "vm1", "apple-services")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.flag.exists())
        self.assertIn("identity=on", self.h.domain_xml("vm1"))
        r = self.omvm("tier", "vm1", "basic")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.flag.exists())
        self.assertNotIn("identity=on", self.h.domain_xml("vm1"))

    def size(self):
        xml = self.h.domain_xml("vm1")
        return (int(re.search(r"<vcpu>(\d+)</vcpu>", xml).group(1)),
                int(re.search(r"<memory unit='GiB'>(\d+)</memory>", xml).group(1)))

    def test_tier_keeps_the_vms_size(self):
        self.define(CPUS="3", RAM_GIB="5")
        self.assertEqual(self.size(), (3, 5))
        # Different sizes in the environment do not resize the VM.
        r = self.omvm("tier", "vm1", "apple-services", CPUS="2", RAM="7G", RAM_GIB=None)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.size(), (3, 5))
        r = self.omvm("tier", "vm1", "basic", CPUS="6", RAM_GIB="9")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.size(), (3, 5))

    def test_tier_reads_a_libvirt_normalised_size(self):
        # libvirt itself writes memory in KiB.
        self.define(CPUS="3", RAM_GIB="5")
        p = self.h.domain_path("vm1")
        p.write_text(p.read_text().replace("<memory unit='GiB'>5</memory>", "<memory unit='KiB'>5242880</memory>"))
        r = self.omvm("tier", "vm1", "apple-services")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.size(), (3, 5))


    def test_plain_virt_redefine_keeps_the_vms_size(self):
        self.define(CPUS="3", RAM_GIB="5")
        r = self.omvm("virt", "vm1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.size(), (3, 5))
        # An explicit size still resizes it.
        r = self.omvm("virt", "vm1", CPUS="2", RAM_GIB="4")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.size(), (2, 4))

    def test_redefine_keeps_each_size_value_it_is_not_given(self):
        # Each unset value comes from the old definition on its own: CPUS
        # alone keeps the RAM, RAM / RAM_GIB alone keep the vCPUs.
        self.define(CPUS="3", RAM_GIB="5")
        for env, want in (({"CPUS": "2"}, (2, 5)), ({"RAM_GIB": "4"}, (2, 4)),
                          ({"RAM": "6G"}, (2, 6)), ({"CPUS": "3"}, (3, 6))):
            with self.subTest(env=env):
                r = self.omvm("virt", "vm1", **env)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(self.size(), want)


class TierSwitchLiveVmTests(unittest.TestCase):
    TIMER = "omvm-vm@vm1.timer"

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.h = hz.OmvmEnv(Path(td.name), board=hz.J314C)
        self.flag = self.h.vmdir("vm1") / "apple_services"
        r = self.omvm("virt", "vm1", hz.BUNDLE, "--mode", "remote")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.omvm("start", "vm1")   # running, watchdog on
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.h.state("vm1"), "running")
        self.assertIn(self.TIMER, self.h.units("active"))
        self.h.log.write_text("")

    def omvm(self, *args, **env):
        return self.h.run(*args, OMVM_FAIRPLAY="0", **env)

    def order(self, *needles):
        calls = self.h.calls()
        idx = [calls.index(n) for n in needles]
        self.assertEqual(idx, sorted(idx), calls)

    def test_running_vm_is_shut_down_redefined_and_started_again(self):
        r = self.omvm("tier", "vm1", "apple-services")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("apple-services tier, started again", r.stdout)
        self.assertEqual(self.h.state("vm1"), "running")
        self.assertTrue(self.flag.exists())
        self.assertIn("identity=on", self.h.domain_xml("vm1"))
        self.order(f"systemctl --user stop {self.TIMER}", "virsh shutdown vm1", "virsh define", "virsh start vm1")
        # The exit trap turned the watchdog back on.
        self.assertIn(self.TIMER, self.h.units("active"))

    def test_failed_redefine_says_the_watchdog_starts_it_again(self):
        # The define fails after the shutdown: the exit trap turns the
        # watchdog back on, which starts the unchanged definition again, and
        # the message says so instead of "now off".
        self.h.define_fails.touch()
        r = self.omvm("tier", "vm1", "apple-services")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("its definition is unchanged; the VM is off now, and its watchdog "
                      f"({self.TIMER}, back on) starts it again in its old tier", r.stderr)
        self.assertEqual(self.h.state("vm1"), "shut off")
        self.assertIn(self.TIMER, self.h.units("active"))
        self.assertFalse(self.flag.exists())
        # No watchdog: the VM stays off and the message says how to start it.
        self.h.define_fails.unlink()
        self.assertEqual(self.omvm("start", "vm1").returncode, 0)
        self.h.active_units.write_text("")
        self.h.define_fails.touch()
        r = self.omvm("tier", "vm1", "apple-services")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("its definition is unchanged; the VM is off now (omvm start vm1)", r.stderr)
        self.assertNotIn("watchdog", r.stderr)
        self.assertNotIn(self.TIMER, self.h.units("active"))

    def test_paused_vm_is_resumed_before_the_shutdown(self):
        r = self.omvm("pause", "vm1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.h.state("vm1"), "paused")
        r = self.omvm("tier", "vm1", "apple-services")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.order("virsh resume vm1", "virsh shutdown vm1", "virsh define", "virsh start vm1")
        self.assertEqual(self.h.state("vm1"), "running")
        self.assertIn(self.TIMER, self.h.units("active"))

    def test_same_tier_is_a_no_op(self):
        r = self.omvm("tier", "vm1", "basic")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("vm1 is already in the basic tier", r.stdout)
        for call in ("virsh shutdown", "virsh define", "virsh start", "systemctl --user stop"):
            self.assertNotIn(call, self.h.calls())
        self.assertEqual(self.h.state("vm1"), "running")
        # The same for apple-services once it is there.
        self.assertEqual(self.omvm("tier", "vm1", "apple-services").returncode, 0)
        self.h.log.write_text("")
        r = self.omvm("tier", "vm1", "apple-services")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("already in the apple-services tier", r.stdout)
        self.assertNotIn("virsh shutdown", self.h.calls())
        # Half-switched (flag file without identity=on): redefined, not skipped.
        p = self.h.domain_path("vm1")
        p.write_text(p.read_text().replace(",identity=on", ""))
        r = self.omvm("tier", "vm1", "apple-services")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("identity=on", self.h.domain_xml("vm1"))

    def assert_untouched(self, r, before, mac):
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("nothing changed", r.stderr)
        for call in ("virsh shutdown", "virsh define", "systemctl --user stop"):
            self.assertNotIn(call, self.h.calls())
        self.assertEqual(self.h.state("vm1"), "running")
        self.assertIn(self.TIMER, self.h.units("active"))
        self.assertEqual(self.h.domain_xml("vm1"), before)
        self.assertFalse(self.flag.exists())
        self.assertEqual((self.h.vmdir("vm1") / "mac_wifi0").read_text(), mac)

    def test_failed_preflight_leaves_the_running_vm_alone(self):
        before = self.h.domain_xml("vm1")
        mac = (self.h.vmdir("vm1") / "mac_wifi0").read_text()
        # A malformed host identity provider: libvirt-domain.py refuses it.
        prov = self.h.config / "omvm" / "apple-services" / "identity-provider.json"
        prov.parent.mkdir(parents=True)
        prov.write_text('{"socket": "x"}\n')
        r = self.omvm("tier", "vm1", "apple-services")
        self.assert_untouched(r, before, mac)
        self.assertIn("identity-provider.json", r.stderr)
        prov.unlink()
        # No AVPBooter, then no QEMU.
        fw = self.h.upstream / "artifacts" / "firmware"
        fw.rename(fw.with_name("firmware.away"))
        r = self.omvm("tier", "vm1", "apple-services")
        self.assert_untouched(r, before, mac)
        self.assertIn("no AVPBooter", r.stderr)
        fw.with_name("firmware.away").rename(fw)
        r = self.omvm("tier", "vm1", "apple-services", OMVM_QEMU=str(self.h.base / "no-qemu"))
        self.assert_untouched(r, before, mac)
        self.assertIn("build the graphics stack first", r.stderr)

    def sb_qemu_only(self):
        """No OMVM_QEMU: the graphics stack is an upstream build (sb_qemu), and
        OMVM_APPLE_QEMU (the harness's) names no file."""
        sb = self.h.upstream / "build" / "qemu-sb" / "build" / "qemu-system-aarch64"
        hz.write_executable(sb, "#!/usr/bin/env bash\nexit 0\n")
        return {"OMVM_QEMU": None}

    def test_no_identity_qemu_leaves_the_running_vm_alone(self):
        # Without the identity-enabled QEMU the switch would define identity=on
        # on plain qemu-vmapple, which cannot start it: refused before the
        # watchdog or the guest is touched (the --check preflight stops).
        before = self.h.domain_xml("vm1")
        mac = (self.h.vmdir("vm1") / "mac_wifi0").read_text()
        r = self.omvm("tier", "vm1", "apple-services", **self.sb_qemu_only())
        self.assert_untouched(r, before, mac)
        self.assertIn("needs the identity-enabled QEMU", r.stderr)
        self.assertIn(str(self.h.base / "no-apple-qemu"), r.stderr)
        self.assertNotIn("started again", r.stdout)
        # `omvm virt --tier apple-services` (and its --check) stop the same way.
        for extra in ((), ("--check",)):
            with self.subTest(args=extra):
                r = self.omvm("virt", "vm1", "--tier", "apple-services", *extra, **self.sb_qemu_only())
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("needs the identity-enabled QEMU", r.stderr)
                self.assertEqual(self.h.domain_xml("vm1"), before)
                self.assertFalse(self.flag.exists())
                self.assertNotIn("virsh define", self.h.calls())
        # With it there, the switch goes ahead and the domain runs it.
        aq = self.h.base / "apple-qemu" / "qemu-system-aarch64"
        hz.write_executable(aq, "#!/usr/bin/env bash\nexit 0\n")
        r = self.omvm("tier", "vm1", "apple-services", OMVM_APPLE_QEMU=str(aq), **self.sb_qemu_only())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"<emulator>{aq}</emulator>", self.h.domain_xml("vm1"))
        self.assertEqual(self.h.state("vm1"), "running")

    def test_new_vm_without_identity_qemu_leaves_nothing_behind(self):
        r = self.omvm("virt", "vm2", hz.BUNDLE, "--mode", "remote", "--tier", "apple-services",
                      **self.sb_qemu_only())
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("needs the identity-enabled QEMU", r.stderr)
        self.assertFalse(self.h.vmdir("vm2").exists())
        self.assertFalse(self.h.domain_path("vm2").exists())

    def test_check_writes_nothing(self):
        d = self.h.vmdir("vm1")
        snap = {f.name: f.read_bytes() for f in d.iterdir() if f.is_file()}
        before = self.h.domain_xml("vm1")
        r = self.omvm("virt", "vm1", "--tier", "apple-services", "--check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("checks passed (apple-services tier, remote mode)", r.stdout)
        self.assertEqual({f.name: f.read_bytes() for f in d.iterdir() if f.is_file()}, snap)
        self.assertEqual(self.h.domain_xml("vm1"), before)
        self.assertNotIn("virsh define", self.h.calls())
        self.assertNotIn("virsh autostart", self.h.calls())


class GlobalTierTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.h = hz.OmvmEnv(Path(td.name), board=hz.J314C)

    def test_omvm_tier_never_moves_a_vm_re_added_after_virt_rm(self):
        r = self.h.run("virt", "vm1", hz.BUNDLE, "--mode", "remote", OMVM_FAIRPLAY="0")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.h.run("virt", "rm", "--yes", "vm1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.h.domain_path("vm1").exists())
        self.assertTrue((self.h.vmdir("vm1") / "disk.img").exists())
        r = self.h.run("virt", "vm1", OMVM_TIER="apple-services", OMVM_FAIRPLAY="0")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("identity=on", self.h.domain_xml("vm1"))
        self.assertIn("<tier>basic</tier>", self.h.domain_xml("vm1"))
        self.assertFalse((self.h.vmdir("vm1") / "apple_services").exists())
        # A new VM (no disk yet) still takes OMVM_TIER.
        r = self.h.run("virt", "vm2", hz.BUNDLE, "--mode", "remote", OMVM_TIER="apple-services", OMVM_FAIRPLAY="0")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("identity=on", self.h.domain_xml("vm2"))
        self.assertTrue((self.h.vmdir("vm2") / "apple_services").exists())


if __name__ == "__main__":
    unittest.main()
