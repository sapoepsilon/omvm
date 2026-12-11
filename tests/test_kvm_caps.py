#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The macOS-guest KVM capabilities (KVM_CAP_ARM_NISV_LDST 0x1000,
KVM_CAP_ARM_APPLE_PAUTH 0x1001): share/kvm-caps.py's probe, `omvm kvm-params`
(status, and the cleanup of an old omvm's kvm.* Limine drop-in), the doctor's
checks and the start gate. Offline: the probe's answer and the Limine drop-in
are files in the test directory (tests/omvm_harness.py)."""
import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import omvm_harness as hz

SOURCE = hz.SHARE / "kvm-caps.py"
SPEC = importlib.util.spec_from_file_location("kvm_caps", SOURCE)
CAPS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CAPS)

OLD_DROPIN = ("# omvm: macOS-guest KVM switches, off by default in the patched kernel.\n"
              "# Written by `omvm kvm-params apply`; `omvm kvm-params undo` takes them out.\n"
              'KERNEL_CMDLINE[default]+="kvm.emulate_nisv_ldst=1 kvm.apple_pauth=1"\n')


class ProbeTests(unittest.TestCase):
    def probe(self, answers):
        calls = []
        def ioctl(fd, request, arg):
            calls.append((fd, request, arg))
            return answers[arg]
        with mock.patch.object(CAPS.os, "open", return_value=7) as opened, \
                mock.patch.object(CAPS.os, "close") as closed, \
                mock.patch.object(CAPS.fcntl, "ioctl", side_effect=ioctl):
            caps = CAPS.probe()
        opened.assert_called_once()
        self.assertEqual(opened.call_args.args[0], "/dev/kvm")
        closed.assert_called_once_with(7)
        return caps, calls

    def test_asks_check_extension_for_both_numbers(self):
        caps, calls = self.probe({0x1000: 1, 0x1001: 1})
        self.assertEqual(caps, {"nisv_ldst": True, "apple_pauth": True})
        self.assertEqual(calls, [(7, 0xAE03, 0x1000), (7, 0xAE03, 0x1001)])

    def test_zero_is_not_offered(self):
        caps, _ = self.probe({0x1000: 1, 0x1001: 0})
        self.assertEqual(caps, {"nisv_ldst": True, "apple_pauth": False})

    def test_output_and_exit_codes(self):
        out = io.StringIO()
        with mock.patch.object(CAPS, "probe", return_value={"nisv_ldst": True, "apple_pauth": False}), \
                mock.patch.object(CAPS, "chip", return_value=("M3", False)), \
                contextlib.redirect_stdout(out):
            self.assertEqual(CAPS.main(["kvm-caps.py"]), 0)
        self.assertEqual(out.getvalue(), "nisv_ldst 1\napple_pauth 0\nchip M3\nchip_tested 0\n")
        out = io.StringIO()
        with mock.patch.object(CAPS, "probe", return_value={"nisv_ldst": True, "apple_pauth": True}), \
                mock.patch.object(CAPS, "chip", return_value=("unknown", None)), \
                contextlib.redirect_stdout(out):
            self.assertEqual(CAPS.main(["kvm-caps.py"]), 0)
        self.assertEqual(out.getvalue(), "nisv_ldst 1\napple_pauth 1\nchip unknown\nchip_tested unknown\n")
        err = io.StringIO()
        with mock.patch.object(CAPS, "probe", side_effect=PermissionError(13, "Permission denied")), \
                contextlib.redirect_stderr(err):
            self.assertEqual(CAPS.main(["kvm-caps.py"]), 2)
        self.assertIn("Permission denied", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(CAPS.main(["kvm-caps.py", "a", "b"]), 2)


class ChipTests(unittest.TestCase):
    def chip(self, midrs=(), cpuinfo=None, compatible=None):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for n, midr in enumerate(midrs):
                f = root / f"cpu{n}" / "regs" / "identification" / "midr_el1"
                f.parent.mkdir(parents=True)
                f.write_text(f"0x{midr:016x}\n")
            info = root / "cpuinfo"
            if cpuinfo is not None:
                info.write_text(cpuinfo)
            dt = root / "compatible"
            if compatible is not None:
                dt.write_bytes(b"\0".join(c.encode() for c in compatible) + b"\0")
            with mock.patch.object(CAPS, "MIDR_GLOB", str(root / "cpu[0-9]*" / "regs" / "identification" / "midr_el1")), \
                    mock.patch.object(CAPS, "CPUINFO", str(info)), \
                    mock.patch.object(CAPS, "COMPATIBLE", (str(dt),)):
                return CAPS.chip()

    @staticmethod
    def midr(part, implementer=0x61):
        return (implementer << 24) | (0xF << 16) | (part << 4) | 1

    def test_m1_and_m2_cores_are_tested(self):
        self.assertEqual(self.chip([self.midr(0x028), self.midr(0x029)], compatible=["apple,j314c", "apple,t6001", "apple,arm-platform"]),
                         ("M1 Max", True))
        self.assertEqual(self.chip([self.midr(0x032), self.midr(0x033)]), ("M2", True))

    def test_m3_and_later_cores_are_not(self):
        self.assertEqual(self.chip([self.midr(0x048), self.midr(0x049)], compatible=["apple,j504", "apple,t8122"]),
                         ("M3", False))
        for soc, name in (("t6030", "M3 Pro"), ("t6031", "M3 Max"), ("t6032", "M3 Ultra"), ("t6034", "M3 Max")):
            self.assertEqual(self.chip(compatible=[f"apple,{soc}"]), (name, False))
        self.assertEqual(self.chip([self.midr(0x052)], compatible=["apple,t6041"]), ("M4 Max", False))
        self.assertEqual(self.chip([self.midr(0x052)]), ("unknown", False))
        self.assertEqual(self.chip([self.midr(0x022), self.midr(0xd0b, implementer=0x41)]), ("unknown", False))

    def test_cpuinfo_when_sysfs_has_no_midr(self):
        info = ("processor\t: 0\nCPU implementer\t: 0x61\nCPU part\t: 0x038\n\n"
                "processor\t: 1\nCPU implementer\t: 0x61\nCPU part\t: 0x039\n")
        self.assertEqual(self.chip(cpuinfo=info), ("M2 Max", True))
        info = "processor\t: 0\nCPU implementer\t: 0x61\nCPU part\t: 0x049\n"
        self.assertEqual(self.chip(cpuinfo=info, compatible=["apple,t8122"]), ("M3", False))

    def test_device_tree_alone_and_nothing(self):
        self.assertEqual(self.chip(compatible=["apple,j493", "apple,t8112"]), ("M2", True))
        self.assertEqual(self.chip(compatible=["apple,t8132"]), ("M4", False))
        self.assertEqual(self.chip(), ("unknown", None))


class KvmParamsCommandTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.h = hz.OmvmEnv(Path(self._td.name))

    def tearDown(self):
        self._td.cleanup()

    @property
    def pending(self):
        return self.h.data / "kvm-params.pending"

    def write_dropin(self, text):
        self.h.limine_dropin.parent.mkdir(parents=True, exist_ok=True)
        self.h.limine_dropin.write_text(text)

    def test_status_with_both_offered_needs_no_switches(self):
        r = self.h.run("kvm-params")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("KVM_CAP_ARM_NISV_LDST (0x1000): offered", r.stdout)
        self.assertIn("KVM_CAP_ARM_APPLE_PAUTH (0x1001): offered", r.stdout)
        self.assertIn("no kernel command line switches needed", r.stdout)
        self.assertNotIn("limine-update", self.h.calls())

    def test_status_exit_code_follows_the_capabilities(self):
        for name in ("nisv_ldst", "apple_pauth"):
            with self.subTest(name=name):
                self.h.set_kvm(name, False)
                r = self.h.run("kvm-params", "status")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.h.set_kvm(name, True)
        self.h.set_kvm("nisv_ldst", None)
        r = self.h.run("kvm-params", "status")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("cannot ask /dev/kvm", r.stdout)

    def test_status_on_an_m3_with_both_offered_warns(self):
        self.h.set_kvm("chip", "M3 Pro")
        self.h.set_kvm("chip_tested", "0")
        r = self.h.run("kvm-params", "status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("! macOS VMs are untested on this Mac's chip (M3 Pro) and will most likely fail", r.stdout)
        self.assertNotIn("✗", r.stdout)
        self.h.set_kvm("apple_pauth", False)
        r = self.h.run("kvm-params", "status")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("this Mac's chip (M3 Pro) doesn't give VMs", r.stdout)
        self.assertNotIn("untested", r.stdout)

    def test_status_points_at_an_old_drop_in(self):
        self.write_dropin(OLD_DROPIN)
        r = self.h.run("kvm-params")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("omvm kvm-params undo", r.stdout)

    def test_undo_removes_an_old_omvm_drop_in(self):
        self.write_dropin(OLD_DROPIN)
        r = self.h.run("kvm-params", "undo")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.h.limine_dropin.exists())
        self.assertEqual(self.h.calls().count("limine-update"), 1)
        self.assertFalse(self.pending.exists())
        r = self.h.run("kvm-params", "undo")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("nothing to do", r.stdout)
        self.assertEqual(self.h.calls().count("limine-update"), 1)
        self.assertNotIn("DENIED", self.h.calls())

    def test_apply_is_the_same_cleanup_and_never_adds_switches(self):
        r = self.h.run("kvm-params", "apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("nothing to do", r.stdout)
        self.assertFalse(self.h.limine_dropin.exists())
        self.assertNotIn("limine-update", self.h.calls())
        self.write_dropin(OLD_DROPIN)
        r = self.h.run("kvm-params", "apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.h.limine_dropin.exists())

    def test_undo_keeps_the_users_words_and_lines(self):
        self.write_dropin('# mine\nKERNEL_CMDLINE[default]+="quiet kvm.apple_pauth=0 foo=bar '
                          'kvm.emulate-nisv-ldst=N kvm.apple_pauth=1"\n'
                          "KERNEL_CMDLINE[default]+='kvm.apple_pauth=1 splash'  # note\n"
                          'KERNEL_CMDLINE[default]+="kvm.emulate_nisv_ldst=1"\nOTHER=1\n')
        r = self.h.run("kvm-params", "undo")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.h.limine_dropin.read_text(),
                         '# mine\nKERNEL_CMDLINE[default]+="quiet foo=bar"\n'
                         "KERNEL_CMDLINE[default]+='splash'  # note\nOTHER=1\n")
        self.assertEqual(self.h.calls().count("limine-update"), 1)

    def test_a_drop_in_without_the_switches_is_left_alone(self):
        self.write_dropin('KERNEL_CMDLINE[default]+="mine=1 kvm.other=1"\n')
        r = self.h.run("kvm-params", "undo")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.h.limine_dropin.read_text(), 'KERNEL_CMDLINE[default]+="mine=1 kvm.other=1"\n')
        self.assertNotIn("limine-update", self.h.calls())

    def test_a_failed_limine_update_is_retried(self):
        self.write_dropin('KERNEL_CMDLINE[default]+="mine=1 kvm.apple_pauth=1"\n')
        self.h.limine_fails.touch()
        r = self.h.run("kvm-params", "undo")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("limine-update failed", r.stderr)
        self.assertEqual(self.h.limine_dropin.read_text(), 'KERNEL_CMDLINE[default]+="mine=1"\n')
        self.assertTrue(self.pending.exists())
        r = self.h.run("kvm-params", "status")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("the last limine-update failed", r.stdout)
        self.h.limine_fails.unlink()
        r = self.h.run("kvm-params", "undo")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("running it again", r.stdout)
        self.assertEqual(self.h.calls().count("limine-update"), 2)
        self.assertFalse(self.pending.exists())
        r = self.h.run("kvm-params", "status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_unknown_verb(self):
        r = self.h.run("kvm-params", "enable")
        self.assertEqual(r.returncode, 1)
        self.assertIn("usage: omvm kvm-params [status|undo]", r.stderr)


class DoctorTests(unittest.TestCase):
    def doctor(self, dropin=None, **offered):
        with tempfile.TemporaryDirectory() as td:
            h = hz.OmvmEnv(Path(td))
            for name, value in offered.items():
                h.set_kvm(name, value)
            if dropin is not None:
                h.limine_dropin.parent.mkdir(parents=True)
                h.limine_dropin.write_text(dropin)
            return h.run("doctor").stdout

    def marker(self, out, text):
        lines = [l.strip() for l in out.splitlines() if text in l]
        self.assertEqual(len(lines), 1, out)
        return lines[0][0]

    def test_both_offered(self):
        out = self.doctor()
        self.assertEqual(self.marker(out, "KVM_CAP_ARM_NISV_LDST (0x1000): offered"), "✓")
        self.assertEqual(self.marker(out, "KVM_CAP_ARM_APPLE_PAUTH (0x1001): offered"), "✓")
        self.assertNotIn("kvm.apple_pauth", out)

    def test_a_missing_capability_is_a_failure(self):
        out = self.doctor(nisv_ldst=False)
        self.assertEqual(self.marker(out, "lacks KVM_CAP_ARM_NISV_LDST (0x1000)"), "✗")
        self.assertEqual(self.marker(out, "KVM_CAP_ARM_APPLE_PAUTH (0x1001): offered"), "✓")
        out = self.doctor(apple_pauth=False)
        self.assertEqual(self.marker(out, "does not offer KVM_CAP_ARM_APPLE_PAUTH (0x1001)"), "✗")
        self.assertIn("M1/M2 tested, M3 untested; KVM in VHE mode", out)

    def test_pauth_missing_on_an_m3_names_the_chip(self):
        out = self.doctor(apple_pauth=False, chip="M3", chip_tested="0")
        self.assertEqual(self.marker(out, "this Mac's chip (M3) doesn't give VMs Apple's pointer-authentication "
                                          "registers; macOS VMs need an M1 or M2 Mac"), "✗")
        self.assertNotIn("does not offer KVM_CAP_ARM_APPLE_PAUTH", out)
        self.assertEqual(self.marker(out, "KVM_CAP_ARM_NISV_LDST (0x1000): offered"), "✓")
        out = self.doctor(apple_pauth=False, chip="unknown", chip_tested="0")
        self.assertEqual(self.marker(out, "this Mac's chip doesn't give VMs"), "✗")

    def test_pauth_missing_on_an_m1_blames_the_kernel(self):
        out = self.doctor(apple_pauth=False, chip="M1 Max", chip_tested="1")
        self.assertEqual(self.marker(out, "lacks macOS-guest KVM support: it does not offer "
                                          "KVM_CAP_ARM_APPLE_PAUTH (0x1001) on this M1 Max"), "✗")
        self.assertNotIn("doesn't give VMs", out)

    def test_both_offered_on_an_m3_is_a_warning(self):
        out = self.doctor(chip="M3", chip_tested="0")
        self.assertEqual(self.marker(out, "macOS VMs are untested on this Mac's chip (M3) and will most likely fail"), "!")
        self.assertEqual(self.marker(out, "KVM_CAP_ARM_APPLE_PAUTH (0x1001): offered"), "✓")
        self.assertNotIn("doesn't give VMs", out)
        self.assertNotIn("continuing", out)
        out = self.doctor(chip="M1 Max", chip_tested="1")
        self.assertNotIn("untested on this Mac's chip", out)

    def test_an_old_drop_in_is_a_warning(self):
        out = self.doctor(dropin=OLD_DROPIN)
        self.assertEqual(self.marker(out, "still adds the old kvm.* switches"), "!")


class StartGateTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.h = hz.OmvmEnv(Path(self._td.name))
        self.h.domain_path("macos").write_text("<domain type='kvm'><name>macos</name></domain>\n")

    def tearDown(self):
        self._td.cleanup()

    def test_virt_start_fails_before_libvirt_starts_qemu(self):
        self.h.set_kvm("apple_pauth", False)
        r = self.h.run("start", "macos")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("does not offer KVM_CAP_ARM_APPLE_PAUTH (0x1001)", r.stderr)
        self.assertEqual(self.h.state("macos"), "shut off")
        self.assertNotIn("virsh start", self.h.calls())

    def test_start_on_an_m3_names_the_chip_before_the_kernel(self):
        for name, value in (("nisv_ldst", False), ("apple_pauth", False), ("chip", "M4 Pro"), ("chip_tested", "0")):
            self.h.set_kvm(name, value)
        r = self.h.run("start", "macos")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("this Mac's chip (M4 Pro) doesn't give VMs Apple's pointer-authentication registers; "
                      "macOS VMs need an M1 or M2 Mac", r.stderr)
        self.assertNotIn("lacks KVM_CAP_ARM_NISV_LDST", r.stderr)
        self.assertNotIn("virsh start", self.h.calls())

    def test_start_on_an_m3_with_both_offered_warns_and_goes_on(self):
        self.h.set_kvm("chip", "M3")
        self.h.set_kvm("chip_tested", "0")
        r = self.h.run("start", "macos")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("macOS VMs are untested on this Mac's chip (M3) and will most likely fail; continuing", r.stdout)
        self.assertEqual(self.h.state("macos"), "running")

    def test_start_on_an_m3_without_pauth_names_the_chip(self):
        for name, value in (("apple_pauth", False), ("chip", "M3"), ("chip_tested", "0")):
            self.h.set_kvm(name, value)
        r = self.h.run("start", "macos")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("this Mac's chip (M3) doesn't give VMs Apple's pointer-authentication registers; "
                      "macOS VMs need an M1 or M2 Mac", r.stderr)
        self.assertNotIn("untested", r.stdout + r.stderr)
        self.assertNotIn("virsh start", self.h.calls())

    def test_virt_restart_checks_before_the_shutdown(self):
        self.h.set_state("macos", "running")
        self.h.set_kvm("nisv_ldst", False)
        r = self.h.run("restart", "macos")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("lacks KVM_CAP_ARM_NISV_LDST (0x1000)", r.stderr)
        self.assertEqual(self.h.state("macos"), "running")

    def test_tier_checks_before_the_shutdown(self):
        xml = ("<domain type='kvm'><name>macos</name><devices><graphics type='vnc'/></devices>"
               "<qemu:commandline xmlns:qemu='http://libvirt.org/schemas/domain/qemu/1.0'>"
               "<qemu:arg value='-machine'/><qemu:arg value='uuid=1,aux-ram-share=on,identity=on'/>"
               "</qemu:commandline></domain>")
        d = self.h.vmdir("macos")
        d.mkdir(parents=True, exist_ok=True)
        for f in ("disk.img", "aux.img.trimmed"):
            (d / f).write_bytes(b"x")
        (d / "vm.json").write_text(hz.make_vm_json(1))
        (d / "guest_user").write_text("testuser\n")
        (d / "apple_services").touch()
        self.h.domain_path("macos").write_text(xml)
        self.h.set_state("macos", "running")
        self.h.set_kvm("nisv_ldst", False)
        r = self.h.run("tier", "macos", "basic", OMVM_FAIRPLAY="0")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("lacks KVM_CAP_ARM_NISV_LDST (0x1000)", r.stderr)
        self.assertEqual(self.h.state("macos"), "running")
        self.assertNotIn("virsh shutdown", self.h.calls())
        self.assertIn("identity=on", self.h.domain_path("macos").read_text())
        self.h.set_kvm("nisv_ldst", True)
        r = self.h.run("tier", "macos", "basic", OMVM_FAIRPLAY="0")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.h.state("macos"), "running")
        self.assertNotIn("identity=on", self.h.domain_path("macos").read_text())

    def test_gui_and_setup_fail_before_qemu(self):
        self.h.set_kvm("nisv_ldst", False)
        r = self.h.run("gui", "macos")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("lacks KVM_CAP_ARM_NISV_LDST (0x1000)", r.stderr)
        self.assertNotIn("vm-run.sh", self.h.calls())
        (self.h.images / (hz.BUNDLE.rsplit("-v", 1)[0] + "-restore")).mkdir(parents=True)
        r = self.h.run("setup", OMVM_GUEST_USER="testuser")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("lacks KVM_CAP_ARM_NISV_LDST (0x1000)", r.stderr)
        self.h.set_kvm("nisv_ldst", True)
        r = self.h.run("gui", "macos")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("vm-run.sh", self.h.calls())
        r = self.h.run("setup", OMVM_GUEST_USER="testuser")
        self.assertNotIn("KVM_CAP_ARM", r.stderr)
        self.assertNotIn("no restored bundle", r.stderr)

    def test_virt_start_with_both_offered(self):
        r = self.h.run("start", "macos")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.h.state("macos"), "running")

    def test_an_unreadable_probe_stops_a_start(self):
        self.h.set_kvm("nisv_ldst", None)
        r = self.h.run("start", "macos")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("cannot ask /dev/kvm", r.stderr)
        self.assertNotIn("virsh start", self.h.calls())

    def test_throwaway_run_and_start_fail_before_qemu(self):
        self.h.set_kvm("nisv_ldst", False)
        self.h.set_kvm("apple_pauth", False)
        r = self.h.run("run", "--", "true")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("lacks KVM_CAP_ARM_NISV_LDST (0x1000)", r.stderr)
        r = self.h.run("start", "scratch", hz.BUNDLE)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("lacks KVM_CAP_ARM_NISV_LDST (0x1000)", r.stderr)
        self.assertNotIn("vm-job.sh", self.h.calls())
        self.assertNotIn("vm-run.sh", self.h.calls())


if __name__ == "__main__":
    unittest.main()
