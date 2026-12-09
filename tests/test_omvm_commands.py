#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""bin/omvm command paths with stubbed host tools (tests/omvm_harness.py):

- An invalid OMVM_TIER (environment or gui.env) stops run, start, setup, virt,
  gui and doctor with "invalid OMVM_TIER", never falling through to a tier.
- A failed `omvm virt` of a new VM leaves nothing behind (OMVM_FRESH): not the
  cloned disk, not the VM directory; files that were there before stay.
- `omvm gui`: basic tier only (warns about OMVM_TIER=apple-services), the v2
  wrapper on the in-process stack, refused on the out-of-process stack.
- `omvm run` keeps stdout for the guest command; `omvm doctor` reports a bad
  size as a failed check and goes on; `omvm start` of an identity=on domain
  checks the board; a basic-tier v2 boot uses the fleet QEMU only when it has
  apple-vendor-cap; `omvm doctor` with OMVM_TIER=apple-services checks the
  J314c gate.
- `omvm virt` refuses a v2 VM (apple_vendor_cap) on a QEMU without
  apple-vendor-cap, and a VM re-added after `omvm virt rm` keeps its display
  mode (VMDIR/domain.xml).
"""
from pathlib import Path
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parent))
import omvm_harness as hz  # noqa: E402


class InvalidTierTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.h = hz.OmvmEnv(Path(self._td.name), vm_json=hz.make_vm_json(1), board=hz.J314C)

    def tearDown(self):
        self._td.cleanup()

    def commands(self):
        return [
            ("run", ("run", hz.BUNDLE, "--", "true")),
            ("start", ("start", "tmp1", hz.BUNDLE)),
            ("setup", ("setup",)),
            ("virt", ("virt", "vm1", hz.BUNDLE, "--mode", "remote")),
            ("gui", ("gui", "g1", hz.BUNDLE)),
            ("doctor", ("doctor",)),
        ]

    def check(self, r, label):
        self.assertEqual(r.returncode, 1, f"{label}: {r.stdout}{r.stderr}")
        self.assertIn("invalid OMVM_TIER='bogus'", r.stderr)
        calls = self.h.calls()
        for s in ("vm-run.sh", "vm-job.sh", "build-qemu.sh", "virsh define", "virsh start"):
            self.assertNotIn(s, calls, label)
        self.assertFalse(self.h.vmdir("vm1").exists(), label)
        self.assertNotIn("apple-services tier", r.stdout + r.stderr, label)

    def test_invalid_tier_in_environment_stops_every_command(self):
        for label, args in self.commands():
            with self.subTest(command=label):
                self.h.log.write_text("")
                self.check(self.h.run(*args, OMVM_TIER="bogus"), label)

    def test_invalid_tier_in_gui_env_stops_every_command(self):
        self.h.set_cfg("OMVM_TIER=bogus\n")
        for label, args in self.commands():
            with self.subTest(command=label):
                self.h.log.write_text("")
                self.check(self.h.run(*args), label)

    def test_invalid_tier_stops_v2_setup_env_for_a_factory_bundle_too(self):
        d = Path(self._td.name) / "v2"
        d.mkdir()
        h = hz.OmvmEnv(d, vm_json=hz.make_vm_json(2), board=hz.J314C)
        for args in (("run", hz.BUNDLE, "--", "true"), ("start", "tmp1", hz.BUNDLE)):
            with self.subTest(args=args):
                r = h.run(*args, OMVM_TIER="apple services")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("invalid OMVM_TIER", r.stderr)
                self.assertNotIn("vm-run.sh", h.calls())
                self.assertNotIn("vm-job.sh", h.calls())

    def test_valid_basic_tier_reaches_the_launcher(self):
        # The control: the same commands go ahead with a valid tier.
        r = self.h.run("run", hz.BUNDLE, "--", "true", OMVM_TIER="basic")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("vm-job.sh true", self.h.calls())
        r = self.h.run("start", "tmp1", hz.BUNDLE, OMVM_TIER="basic")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("vm-run.sh start tmp1", self.h.calls())


class FreshVmCleanupTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.h = hz.OmvmEnv(Path(self._td.name), vm_json=hz.make_vm_json(2), bundle_serial="Z012345678")

    def tearDown(self):
        self._td.cleanup()

    def test_failure_after_cloning_removes_the_new_vm_directory(self):
        # virsh define fails: the cloned disk, vm.json, serial, flags, port and
        # MAC files all go, and so does the directory this run created.
        self.h.define_fails.touch()
        r = self.h.run("virt", "vm1", hz.BUNDLE, "--mode", "remote")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("disk cloned", r.stdout)   # it did get that far
        self.assertFalse(self.h.vmdir("vm1").exists())
        self.assertFalse(self.h.domain_path("vm1").exists())

    def test_failure_keeps_what_was_there_before(self):
        # A directory that already held files (an account file, a pinned MAC):
        # only what this run added is removed.
        d = self.h.vmdir("vm1")
        d.mkdir(parents=True)
        (d / "guest_user").write_text("someone\n")
        (d / "mac_wifi0").write_text("a2:00:00:00:00:01\n")
        (d / "notes.txt").write_text("mine\n")
        self.h.define_fails.touch()
        r = self.h.run("virt", "vm1", hz.BUNDLE, "--mode", "remote")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("disk cloned", r.stdout)   # it did get that far: the cleanup ran
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["guest_user", "mac_wifi0", "notes.txt"])
        self.assertEqual((d / "guest_user").read_text(), "someone\n")
        self.assertEqual((d / "mac_wifi0").read_text(), "a2:00:00:00:00:01\n")

    def test_checks_before_cloning_leave_nothing(self):
        # Explicit local mode without a Wayland session: refused before the clone.
        r = self.h.run("virt", "vm1", hz.BUNDLE, "--mode", "local")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("vm1: local mode requested (no Wayland session", r.stderr)
        self.assertNotIn("disk cloned", r.stdout)
        self.assertFalse(self.h.vmdir("vm1").exists())
        # The apple-services board gate (this fake host is no J314c).
        r = self.h.run("virt", "vm2", hz.BUNDLE, "--mode", "remote", "--tier", "apple-services")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("only verified on J314c", r.stderr)
        self.assertFalse(self.h.vmdir("vm2").exists())
        # A macOS 27 guest without the 27-era AVPBooter (an existing directory
        # with only guest_major: it stays as it was).
        d = self.h.vmdir("vm3")
        d.mkdir(parents=True)
        (d / "guest_major").write_text("27\n")
        r = self.h.run("virt", "vm3", hz.BUNDLE, "--mode", "remote", OMVM_QEMU27=str(self.h.qemu))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("needs the 27-era AVPBooter", r.stderr)
        self.assertEqual([p.name for p in d.iterdir()], ["guest_major"])
        self.assertNotIn("virsh define", self.h.calls())

    def test_a_failed_redefine_keeps_the_existing_vm(self):
        r = self.h.run("virt", "vm1", hz.BUNDLE, "--mode", "remote")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        before = sorted(p.name for p in self.h.vmdir("vm1").iterdir())
        xml = self.h.domain_xml("vm1")
        self.h.define_fails.touch()
        r = self.h.run("virt", "vm1")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(sorted(p.name for p in self.h.vmdir("vm1").iterdir()), before)
        self.assertTrue((self.h.vmdir("vm1") / "disk.img").exists())
        self.assertEqual(self.h.domain_xml("vm1"), xml)


class RunStartDoctorTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_run_keeps_stdout_for_the_guest_command(self):
        # A v2 bundle (an `ok` line) and an oversized CPUS (a warning): both on
        # stderr, so x=$(omvm run -- cmd) holds only the command's output.
        h = hz.OmvmEnv(self.base, vm_json=hz.make_vm_json(2))
        # The guest command's own output (vm-job.sh's stdout) must reach stdout.
        job = h.upstream / "scripts" / "vm-job.sh"
        job.write_text(job.read_text().replace("exit 0\n", "echo guest-output-marker\nexit 0\n"))
        r = h.run("run", hz.BUNDLE, "--", "true", CPUS="4096")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout, "guest-output-marker\n")
        self.assertNotIn("guest-output-marker", r.stderr)
        self.assertIn("factory-model (v2) restore, basic tier", r.stderr)
        self.assertIn("CPUS=4096 is more than", r.stderr)
        self.assertIn("vm-job.sh true", h.calls())

    def test_doctor_reports_a_bad_size_and_goes_on(self):
        h = hz.OmvmEnv(self.base)
        r = h.run("doctor", CPUS="0")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("invalid guest size (CPUS='0'", r.stdout)
        self.assertNotIn("error:", r.stderr)
        # The rest of the report still printed.
        self.assertIn("guest image: " + hz.BUNDLE, r.stdout)

    def test_doctor_kernel_advice(self):
        # A kernel without the macOS-guest KVM patches (no emulate_nisv_ldst
        # parameter): the full advice, a failed check, and no pacman -Syu.
        h = hz.OmvmEnv(self.base)
        h.set_kvm("emulate_nisv_ldst", None)
        r = h.run("doctor")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("macOS-guest KVM patches missing from the running kernel (", r.stdout)
        self.assertIn("boot a linux-aurora built from sapoepsilon/linux-aurora branch vmapple/kvm-macos-guest "
                      "(keep linux-aurora-vmapple installed until then); see README \"Kernel\"", r.stdout)
        self.assertNotIn("pacman -Syu", r.stdout)
        self.assertNotIn("running macOS-guest KVM kernel", r.stdout)
        # With the patches: the kernel is named, and no advice.
        h.set_kvm("emulate_nisv_ldst", "Y")
        r = h.run("doctor")
        self.assertIn("running macOS-guest KVM kernel", r.stdout)
        self.assertNotIn("macOS-guest KVM patches missing", r.stdout)
        self.assertNotIn("pacman -Syu", r.stdout)

    def test_doctor_apple_services_tier_checks_the_board(self):
        # The gate setup, run and virt apply: a failed check off J314c, a
        # passed one on it; the basic tier never asks.
        for board, ok in ((hz.J413, False), (None, False), (hz.J314C, True)):
            with self.subTest(board=board), tempfile.TemporaryDirectory() as td:
                h = hz.OmvmEnv(Path(td), board=board)
                r = h.run("doctor", OMVM_TIER="apple-services")
                self.assertIn("profile tier: apple-services", r.stdout)
                if ok:
                    self.assertIn("apple-services board: J314c (apple,j314c)", r.stdout)
                    self.assertNotIn("only verified on J314c", r.stdout)
                else:
                    self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                    self.assertIn("the apple-services tier (SEP/UID1/FairPlay) is only verified on J314c", r.stdout)
                    self.assertIn("apple,j413" if board else "unknown, no device tree", r.stdout)
                    self.assertNotIn("apple-services board: J314c", r.stdout)
                r = h.run("doctor", OMVM_TIER="basic")
                self.assertNotIn("only verified on J314c", r.stdout)
                self.assertNotIn("apple-services board", r.stdout)

    def apple_domain(self, h, name):
        h.domain_path(name).write_text(
            f"<domain type='kvm'><name>{name}</name>"
            "<qemu:commandline xmlns:qemu='http://libvirt.org/schemas/domain/qemu/1.0'>"
            "<qemu:arg value='uuid=1,aux-ram-share=on,identity=on'/></qemu:commandline></domain>\n")

    def test_start_of_an_identity_domain_checks_the_board(self):
        for board, ok in ((hz.J413, False), (hz.J314C, True)):
            with self.subTest(ok=ok):
                d = self.base / ("ok" if ok else "no")
                d.mkdir()
                h = hz.OmvmEnv(d, board=board)
                self.apple_domain(h, "vm1")
                r = h.run("start", "vm1")
                if ok:
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertIn("virsh start vm1", h.calls())
                else:
                    self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                    self.assertIn("only verified on J314c", r.stderr)
                    self.assertNotIn("virsh start", h.calls())


class FleetQemuTests(unittest.TestCase):
    """v2_setup_env (basic tier): an upstream fleet QEMU is used only when its
    vmapple-virtio-blk-pci takes apple-vendor-cap."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.h = hz.OmvmEnv(Path(self._td.name), vm_json=hz.make_vm_json(2))
        self.fleet = self.h.upstream / "build/qemu-fleet/vendor/qemu/build/qemu-system-aarch64"

    def tearDown(self):
        self._td.cleanup()

    def fleet_qemu(self, has_cap):
        props = "  apple-vendor-cap=<bool>  (default: false)\n" if has_cap else ""
        hz.write_executable(self.fleet, (
            "#!/usr/bin/env bash\n"
            "if [ \"$1 $2\" = \"-device vmapple-virtio-blk-pci,help\" ]; then\n"
            f"  printf 'vmapple-virtio-blk-pci options:\\n  variant=<str>\\n{props}'\n"
            "fi\nexit 0\n"))

    def v2_qemu(self, **env):
        r = self.h.run("run", hz.BUNDLE, "--", "true", **env)
        line = [l for l in self.h.calls().splitlines() if l.startswith("vm-job.sh")]
        return r, (line[-1] if line else "")

    def test_fleet_with_the_property_is_preferred(self):
        self.fleet_qemu(True)
        r, line = self.v2_qemu()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"OMVM_V2_QEMU={self.fleet} ", line)

    def test_fleet_without_the_property_falls_back(self):
        self.fleet_qemu(False)
        r, line = self.v2_qemu()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"OMVM_V2_QEMU={self.h.qemu} ", line)

    def test_fleet_without_the_property_and_nothing_else_stops(self):
        # The harness pins OMVM_PKG_QEMU to a missing file: an installed
        # qemu-vmapple on this host does not count.
        self.fleet_qemu(False)
        r, line = self.v2_qemu(OMVM_QEMU=None)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("no basic-tier QEMU with apple-vendor-cap", r.stderr)
        self.assertIn("lacks it without patches/graphics/qemu/0004", r.stderr)
        self.assertEqual(line, "")


    def test_explicit_qemu_bin_without_the_property_is_refused(self):
        # QEMU_BIN wins over every other choice, but not over the property: a
        # v2 guest on a QEMU without it panics at boot.
        plain = self.h.base / "plain-qemu" / "qemu-system-aarch64"
        hz.write_executable(plain, "#!/usr/bin/env bash\nexit 0\n")
        r, line = self.v2_qemu(QEMU_BIN=str(plain))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"no basic-tier QEMU with apple-vendor-cap at {plain} (QEMU_BIN)", r.stderr)
        self.assertEqual(line, "")
        # One that has it is used as given, though another capable QEMU
        # (OMVM_QEMU) would be picked without it.
        capable = self.h.base / "capable-qemu" / "qemu-system-aarch64"
        hz.write_executable(capable, self.h.qemu.read_text())
        self.fleet_qemu(False)
        r, line = self.v2_qemu(QEMU_BIN=str(capable))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"OMVM_V2_QEMU={capable} ", line)


class GuiTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def env(self, version):
        h = hz.OmvmEnv(self.base, vm_json=hz.make_vm_json(version), bundle_serial="Z012345678")
        # The out-of-process stack "built" (so no ~15 min build is attempted).
        oop = h.upstream / "build" / "qemu-oop"
        hz.write_executable(oop / "qemu" / "build" / "qemu-system-aarch64", "#!/bin/sh\nexit 0\n")
        hz.write_executable(oop / "reims" / "target" / "release" / "reims-vgpu-backend", "#!/bin/sh\nexit 0\n")
        return h

    def test_v2_bundle_on_the_out_of_process_stack_is_refused(self):
        h = self.env(2)
        r = h.run("gui", "g1", hz.BUNDLE, OMVM_GFX_STACK="oop")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("is a factory-model (v2) restore: it needs qemu-vmapple's apple-vendor-cap", r.stderr)
        self.assertNotIn("vm-run.sh", h.calls())

    def test_v1_bundle_on_the_out_of_process_stack_runs(self):
        h = self.env(1)
        r = h.run("gui", "g1", hz.BUNDLE, OMVM_GFX_STACK="oop")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        line = [l for l in h.calls().splitlines() if l.startswith("vm-run.sh start g1")][0]
        self.assertIn("QEMU_BIN=" + str(h.upstream / "build/qemu-oop/qemu/build/qemu-system-aarch64"), line)

    def test_v2_bundle_on_the_in_process_stack_uses_the_basic_wrapper(self):
        h = self.env(2)
        # A stray apple-services serial in the environment must not reach QEMU.
        r = h.run("gui", "g1", hz.BUNDLE, OMVM_V2_SERIAL="ZSTRAY0001", OMVM_V2_IDENTITY="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        line = [l for l in h.calls().splitlines() if l.startswith("vm-run.sh start g1")][0]
        self.assertIn(f"QEMU_BIN={hz.SHARE / 'qemu-v2.sh'} ", line)
        self.assertIn(f"OMVM_V2_QEMU={h.qemu} ", line)
        self.assertIn("OMVM_V2_IDENTITY=0 ", line)
        self.assertIn("OMVM_V2_SERIAL= ", line)

    def test_v2_bundle_on_a_qemu_without_vendor_cap_is_refused(self):
        # The in-process stack's QEMU (here a local build without patch 0004)
        # gets the same check as v2_setup_env: refused, nothing started.
        h = self.env(2)
        hz.write_executable(h.qemu, "#!/usr/bin/env bash\nexit 0\n")
        r = h.run("gui", "g1", hz.BUNDLE)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"{h.qemu} has no apple-vendor-cap", r.stderr)
        self.assertNotIn("vm-run.sh", h.calls())
        # A v1 bundle needs no property.
        d = self.base / "v1"
        d.mkdir()
        self.base, base = d, self.base
        try:
            h1 = self.env(1)
        finally:
            self.base = base
        hz.write_executable(h1.qemu, "#!/usr/bin/env bash\nexit 0\n")
        r = h1.run("gui", "g1", hz.BUNDLE)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("vm-run.sh start g1", h1.calls())

    def test_gui_warns_that_it_runs_the_basic_tier_only(self):
        h = self.env(2)
        r = h.run("gui", "g1", hz.BUNDLE, OMVM_TIER="apple-services")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("omvm gui runs the basic tier only (OMVM_TIER=apple-services is ignored here", r.stdout)
        self.assertIn("OMVM_V2_IDENTITY=0 ", h.calls())
        r = h.run("gui", "g2", hz.BUNDLE, OMVM_TIER="basic")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("basic tier only", r.stdout)
        self.assertIn("vm-run.sh start g2", h.calls())


class VirtTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_v2_vm_on_a_qemu_without_vendor_cap_is_refused(self):
        # A new VM from a v2 restore would get apple-vendor-cap=on, which this
        # QEMU (a local build without patch 0004) rejects at start: refused
        # before anything is cloned or defined.
        h = hz.OmvmEnv(self.base, vm_json=hz.make_vm_json(2))
        hz.write_executable(h.qemu, "#!/usr/bin/env bash\nexit 0\n")
        r = h.run("virt", "vm1", hz.BUNDLE, "--mode", "remote")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"vm1: factory-model (v2) VM: {h.qemu} has no apple-vendor-cap", r.stderr)
        self.assertNotIn("disk cloned", r.stdout)
        self.assertFalse(h.vmdir("vm1").exists())
        self.assertNotIn("virsh define", h.calls())

    def test_existing_vendor_cap_vm_on_a_qemu_without_it_is_refused(self):
        h = hz.OmvmEnv(self.base, vm_json=hz.make_vm_json(2))
        r = h.run("virt", "vm1", hz.BUNDLE, "--mode", "remote")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((h.vmdir("vm1") / "apple_vendor_cap").exists())
        xml = h.domain_xml("vm1")
        hz.write_executable(h.qemu, "#!/usr/bin/env bash\nexit 0\n")
        r = h.run("virt", "vm1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("has no apple-vendor-cap", r.stderr)
        self.assertIn("its definition is unchanged", r.stderr)
        self.assertEqual(h.domain_xml("vm1"), xml)

    def test_v1_vm_needs_no_vendor_cap(self):
        h = hz.OmvmEnv(self.base, vm_json=hz.make_vm_json(1))
        hz.write_executable(h.qemu, "#!/usr/bin/env bash\nexit 0\n")
        r = h.run("virt", "vm1", hz.BUNDLE, "--mode", "remote")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("apple-vendor-cap", h.domain_xml("vm1"))

    def test_a_vm_readded_after_rm_keeps_its_display_mode(self):
        # Remote, removed from libvirt (disk and VMDIR/domain.xml kept), then
        # re-added with nothing asked: still remote, also when OMVM_MODE says
        # local (that is for new VMs only).
        h = hz.OmvmEnv(self.base)
        r = h.run("virt", "vm1", hz.BUNDLE, "--mode", "remote")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = h.run("virt", "rm", "--yes", "vm1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(h.domain_path("vm1").exists())
        self.assertTrue((h.vmdir("vm1") / "domain.xml").exists())
        h.set_cfg("OMVM_MODE=local\n")
        r = h.run("virt", "vm1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("local mode requested", r.stderr)
        self.assertNotIn("local display unavailable", r.stdout)
        dom = ET.fromstring(h.domain_xml("vm1"))
        self.assertIsNotNone(dom.find("devices/graphics[@type='vnc']"))


if __name__ == "__main__":
    unittest.main()
