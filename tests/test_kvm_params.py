#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The macOS-guest KVM switches (kvm.emulate_nisv_ldst=1, kvm.apple_pauth=1):
share/kvm-cmdline.py's drop-in edits, `omvm kvm-params`, the doctor's checks
and the start gate. Offline: sysfs, /proc/cmdline and the Limine drop-in are
files in the test directory (tests/omvm_harness.py)."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import omvm_harness as hz

EDITOR = hz.SHARE / "kvm-cmdline.py"
ON = "kvm.emulate_nisv_ldst=1 kvm.apple_pauth=1"


def edit(mode, text):
    r = subprocess.run([sys.executable, "-I", str(EDITOR), mode], input=text,
                       capture_output=True, text=True, timeout=30)
    return r.returncode, r.stdout


def cmdline_words(text):
    """Every word on the drop-in's KERNEL_CMDLINE lines, in order."""
    words = []
    for line in text.splitlines():
        if line.lstrip().startswith("KERNEL_CMDLINE"):
            words += line.split('"')[1].split()
    return words


class CmdlineEditorTests(unittest.TestCase):
    def test_apply_on_nothing_writes_one_line_with_both(self):
        rc, out = edit("apply", "")
        self.assertEqual(rc, 0)
        self.assertIn(f'KERNEL_CMDLINE[default]+="{ON}"\n', out)
        self.assertEqual(cmdline_words(out), ON.split())

    def test_apply_is_idempotent(self):
        _, once = edit("apply", "")
        _, twice = edit("apply", once)
        self.assertEqual(once, twice)
        self.assertEqual(cmdline_words(twice).count("kvm.apple_pauth=1"), 1)

    def test_apply_replaces_other_values_in_place_and_keeps_other_args(self):
        text = ('# mine\nKERNEL_CMDLINE[default]+="quiet kvm.apple_pauth=0 foo=bar '
                'kvm.emulate-nisv-ldst=N kvm.apple_pauth=1"\nOTHER=1\n')
        rc, out = edit("apply", text)
        self.assertEqual(rc, 0)
        self.assertEqual(cmdline_words(out), ["quiet", "kvm.apple_pauth=1", "foo=bar", "kvm.emulate_nisv_ldst=1"])
        self.assertTrue(out.startswith("# mine\n"))
        self.assertIn("OTHER=1\n", out)
        self.assertNotIn("=0", out)

    def test_apply_adds_a_missing_switch_to_the_existing_line(self):
        _, out = edit("apply", 'KERNEL_CMDLINE[default]+="a=1 kvm.apple_pauth=0"\n')
        self.assertEqual(out, 'KERNEL_CMDLINE[default]+="a=1 kvm.apple_pauth=1 kvm.emulate_nisv_ldst=1"\n')

    def test_undo_removes_exactly_the_two_switches(self):
        _, out = edit("apply", '# keep\nKERNEL_CMDLINE[default]+="a=1 kvm.apple_pauth=0 b kvm.other=0"\n')
        rc, undone = edit("undo", out)
        self.assertEqual(rc, 0)
        self.assertEqual(undone, '# keep\nKERNEL_CMDLINE[default]+="a=1 b kvm.other=0"\n')

    def test_single_quotes_and_a_trailing_comment_are_edited_in_place(self):
        for text in ("KERNEL_CMDLINE[default]+='quiet kvm.apple_pauth=0'\n",
                     'KERNEL_CMDLINE[default]+="quiet kvm.apple_pauth=0"  # mine\n'):
            with self.subTest(text=text):
                rc, out = edit("apply", text)
                self.assertEqual(rc, 0)
                self.assertEqual(len(out.splitlines()), 1, out)
                self.assertNotIn("=0", out)
                self.assertIn("kvm.apple_pauth=1 kvm.emulate_nisv_ldst=1", out)
                rc, undone = edit("undo", out)
                self.assertEqual(rc, 0)
                self.assertEqual(undone, text.replace(" kvm.apple_pauth=0", ""))
        rc, undone = edit("undo", "KERNEL_CMDLINE[default]+='kvm.apple_pauth=0'\n")
        self.assertEqual((rc, undone), (3, ""))

    def test_lines_without_a_switch_keep_their_spacing(self):
        text = 'KERNEL_CMDLINE[default]+="a   b"\nKERNEL_CMDLINE[default]+="c  kvm.apple_pauth=1  kvm.emulate_nisv_ldst=1"\n'
        _, out = edit("apply", text)
        self.assertEqual(out, text)
        _, undone = edit("undo", out)
        self.assertEqual(undone, 'KERNEL_CMDLINE[default]+="a   b"\nKERNEL_CMDLINE[default]+="c"\n')

    def test_undo_of_its_own_file_leaves_nothing(self):
        _, out = edit("apply", "")
        rc, undone = edit("undo", out)
        self.assertEqual(rc, 3)
        self.assertEqual(cmdline_words(undone), [])


class KvmParamsCommandTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.h = hz.OmvmEnv(Path(self._td.name))

    def tearDown(self):
        self._td.cleanup()

    @property
    def pending(self):
        return self.h.data / "kvm-params.pending"

    def test_apply_twice_then_undo(self):
        r = self.h.run("kvm-params", "apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        text = self.h.limine_dropin.read_text()
        self.assertEqual(cmdline_words(text), ON.split())
        self.assertEqual(self.h.calls().count("limine-update"), 1)
        # Nothing changed and the last limine-update succeeded: not run again.
        r = self.h.run("kvm-params", "apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already has both", r.stdout)
        self.assertNotIn("last limine-update failed", r.stdout)
        self.assertEqual(self.h.limine_dropin.read_text(), text)
        self.assertEqual(self.h.calls().count("limine-update"), 1)
        self.assertFalse(self.pending.exists())
        r = self.h.run("kvm-params", "undo")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.h.limine_dropin.exists())
        self.assertEqual(self.h.calls().count("limine-update"), 2)
        self.assertNotIn("DENIED", self.h.calls())

    def test_apply_keeps_the_users_args_and_replaces_zero(self):
        self.h.limine_dropin.parent.mkdir(parents=True)
        self.h.limine_dropin.write_text('KERNEL_CMDLINE[default]+="mine=1 kvm.apple_pauth=0"\n')
        r = self.h.run("kvm-params", "apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(cmdline_words(self.h.limine_dropin.read_text()),
                         ["mine=1", "kvm.apple_pauth=1", "kvm.emulate_nisv_ldst=1"])
        r = self.h.run("kvm-params", "undo")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.h.limine_dropin.read_text(), 'KERNEL_CMDLINE[default]+="mine=1"\n')

    def test_a_failed_limine_update_is_retried_by_the_next_apply(self):
        # The drop-in is written, then limine-update fails: the boot entries
        # still have the old line, so a second apply must run it again (not
        # report "already has both"), and status must say so meanwhile.
        self.h.limine_fails.touch()
        r = self.h.run("kvm-params", "apply")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("limine-update failed", r.stderr)
        self.assertEqual(cmdline_words(self.h.limine_dropin.read_text()), ON.split())
        self.assertTrue(self.pending.exists())
        r = self.h.run("kvm-params", "status")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("the last limine-update failed", r.stdout)
        # Still failing: still pending, still an error.
        r = self.h.run("kvm-params", "apply")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("last limine-update failed: running it again", r.stdout)
        self.assertTrue(self.pending.exists())
        self.assertEqual(self.h.calls().count("limine-update"), 2)
        # Fixed: the retry runs it and clears the marker.
        self.h.limine_fails.unlink()
        r = self.h.run("kvm-params", "apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("running it again", r.stdout)
        self.assertIn("Limine entries regenerated", r.stdout)
        self.assertEqual(self.h.calls().count("limine-update"), 3)
        self.assertFalse(self.pending.exists())
        r = self.h.run("kvm-params", "status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # And now nothing to do.
        r = self.h.run("kvm-params", "apply")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.h.calls().count("limine-update"), 3)

    def test_a_failed_limine_update_is_retried_by_the_next_undo(self):
        r = self.h.run("kvm-params", "apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.h.limine_fails.touch()
        r = self.h.run("kvm-params", "undo")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse(self.h.limine_dropin.exists())
        self.assertTrue(self.pending.exists())
        self.assertEqual(self.h.calls().count("limine-update"), 2)
        # The drop-in is gone, but the boot entries still have the switches:
        # not "nothing to undo".
        self.h.limine_fails.unlink()
        r = self.h.run("kvm-params", "undo")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("nothing to undo", r.stdout)
        self.assertIn("running it again", r.stdout)
        self.assertEqual(self.h.calls().count("limine-update"), 3)
        self.assertFalse(self.pending.exists())
        r = self.h.run("kvm-params", "undo")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("nothing to undo", r.stdout)
        self.assertEqual(self.h.calls().count("limine-update"), 3)

    def test_a_failed_undo_of_part_of_a_file_is_retried(self):
        self.h.limine_dropin.parent.mkdir(parents=True)
        self.h.limine_dropin.write_text('KERNEL_CMDLINE[default]+="mine=1 kvm.apple_pauth=1"\n')
        self.h.limine_fails.touch()
        r = self.h.run("kvm-params", "undo")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.h.limine_dropin.read_text(), 'KERNEL_CMDLINE[default]+="mine=1"\n')
        self.h.limine_fails.unlink()
        r = self.h.run("kvm-params", "undo")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("already lacks both switches, but the last limine-update failed", r.stdout)
        self.assertEqual(self.h.calls().count("limine-update"), 2)
        self.assertFalse(self.pending.exists())

    def test_undo_without_a_drop_in_changes_nothing(self):
        r = self.h.run("kvm-params", "undo")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("limine-update", self.h.calls())

    def test_status_reports_both(self):
        self.h.set_kvm("apple_pauth", "N")
        r = self.h.run("kvm-params")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("kvm.emulate_nisv_ldst: Y", r.stdout)
        self.assertIn("dmesg | grep -i pauth", r.stdout)

    def test_status_exit_code(self):
        # 0 only when both switches read Y; off or missing is 1 (scripts and
        # the GUI can test it).
        r = self.h.run("kvm-params", "status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for name, value in (("emulate_nisv_ldst", "N"), ("emulate_nisv_ldst", None), ("apple_pauth", "N")):
            with self.subTest(name=name, value=value):
                self.h.set_kvm(name, value)
                r = self.h.run("kvm-params", "status")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.h.set_kvm(name, "Y")
        # A kernel from before kvm.apple_pauth existed (the public
        # vmapple/kvm-macos-guest head, an older omvm's side kernel): nothing
        # to set there, so 0 with a warning.
        self.h.set_kvm("apple_pauth", None)
        r = self.h.run("kvm-params", "status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("predates the switch", r.stdout + r.stderr)
        self.h.set_kvm("apple_pauth", "Y")
        r = self.h.run("kvm-params")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class DoctorTests(unittest.TestCase):
    def doctor(self, cmdline="root=UUID=0 rw\n", **values):
        with tempfile.TemporaryDirectory() as td:
            h = hz.OmvmEnv(Path(td))
            h.proc_cmdline.write_text(cmdline)
            for name, value in values.items():
                h.set_kvm(name, value)
            return h.run("doctor").stdout

    def test_both_on(self):
        out = self.doctor()
        self.assertIn("kvm.emulate_nisv_ldst: Y", out)
        self.assertIn("kvm.apple_pauth: Y", out)

    def test_emulate_nisv_ldst_off_or_missing(self):
        out = self.doctor(emulate_nisv_ldst="N")
        self.assertIn("kvm.emulate_nisv_ldst is N (off)", out)
        self.assertIn("omvm kvm-params apply", out)
        self.assertIn("kvm.apple_pauth: Y", out)
        out = self.doctor(emulate_nisv_ldst=None)
        self.assertIn("macOS-guest KVM patches missing", out)

    def test_apple_pauth_off_missing_or_refused(self):
        out = self.doctor(apple_pauth="N")
        self.assertIn("kvm.apple_pauth is N (off)", out)
        self.assertIn("then reboot", out)
        self.assertIn("kvm.emulate_nisv_ldst: Y", out)
        out = self.doctor(apple_pauth=None, emulate_nisv_ldst=None)
        self.assertIn("lacks the Apple PAuth KVM patch", out)
        # A kernel with the NISV switch but none for PAuth predates the
        # opt-in: accepted, with a warning.
        out = self.doctor(apple_pauth=None)
        self.assertIn("predates the switch", out)
        self.assertNotIn("lacks the Apple PAuth KVM patch", out)
        # On the running command line, yet N: the kernel refused it.
        out = self.doctor(cmdline=f"root=UUID=0 rw {ON}\n", apple_pauth="N")
        self.assertIn("the kernel refused it", out)
        self.assertIn("dmesg | grep -i pauth", out)

    def test_any_enabled_spelling_on_the_command_line_counts(self):
        # The kernel reads kvm.apple_pauth=Y (or y, 1, on, a bare name, or
        # kvm.apple-pauth) as on: N then means it refused it, not that it is
        # missing from the command line. The last occurrence wins.
        for word in ("kvm.apple_pauth=1", "kvm.apple_pauth=Y", "kvm.apple_pauth=y", "kvm.apple_pauth=on",
                     "kvm.apple_pauth=true", "kvm.apple_pauth", "kvm.apple-pauth=Y",
                     "kvm.apple_pauth=0 kvm.apple_pauth=Y"):
            with self.subTest(word=word):
                out = self.doctor(cmdline=f"root=UUID=0 rw {word} quiet\n", apple_pauth="N")
                self.assertIn("the kernel refused it", out)
                self.assertIn("dmesg | grep -i pauth", out)
        for word in ("kvm.apple_pauth=0", "kvm.apple_pauth=N", "kvm.apple_pauth=off", "kvm.apple_pauthx=1",
                     "xkvm.apple_pauth=1", "kvm.apple_pauth=Y kvm.apple_pauth=n", "kvm.apple_pauth_other=1"):
            with self.subTest(word=word):
                out = self.doctor(cmdline=f"root=UUID=0 rw {word}\n", apple_pauth="N")
                self.assertNotIn("the kernel refused it", out)
                self.assertIn("kvm.apple_pauth is N (off)", out)
                self.assertIn("then reboot", out)

    def test_one_reads_as_y(self):
        self.assertIn("kvm.apple_pauth: Y", self.doctor(apple_pauth="1"))

    def test_off_switch_is_a_failure_and_a_predating_kernel_a_warning(self):
        """doctor always exits 1 in the harness (no /dev/kvm), so the line's marker is what
        says whether a switch counts as a failure: ✗ off, ! not in the kernel, ✓ on."""
        def marker(out, text):
            lines = [l.strip() for l in out.splitlines() if text in l]
            self.assertEqual(len(lines), 1, out)
            return lines[0][0]
        out = self.doctor(emulate_nisv_ldst="N")
        self.assertEqual(marker(out, "kvm.emulate_nisv_ldst is N"), "✗")
        self.assertEqual(marker(out, "kvm.apple_pauth: Y"), "✓")
        out = self.doctor(apple_pauth="N")
        self.assertEqual(marker(out, "kvm.apple_pauth is N"), "✗")
        out = self.doctor(apple_pauth=None)
        self.assertEqual(marker(out, "predates the switch"), "!")
        self.assertEqual(marker(out, "kvm.emulate_nisv_ldst: Y"), "✓")


class StartGateTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.h = hz.OmvmEnv(Path(self._td.name))
        self.h.domain_path("macos").write_text("<domain type='kvm'><name>macos</name></domain>\n")

    def tearDown(self):
        self._td.cleanup()

    def test_virt_start_fails_before_libvirt_starts_qemu(self):
        self.h.set_kvm("apple_pauth", "N")
        self.h.proc_cmdline.write_text("root=UUID=0 rw\n")
        r = self.h.run("start", "macos")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("kvm.apple_pauth is N", r.stderr)
        self.assertIn("omvm kvm-params", r.stderr)
        self.assertEqual(self.h.state("macos"), "shut off")
        self.assertNotIn("virsh start", self.h.calls())

    def test_virt_restart_checks_before_the_shutdown(self):
        self.h.set_state("macos", "running")
        self.h.set_kvm("emulate_nisv_ldst", "N")
        r = self.h.run("restart", "macos")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("kvm.emulate_nisv_ldst is N", r.stderr)
        self.assertEqual(self.h.state("macos"), "running")

    def test_tier_checks_before_the_shutdown(self):
        """`omvm tier` restarts a running VM in the new tier: with a switch off it must refuse
        while the guest still runs, not shut it down and then fail to start it."""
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
        self.h.set_kvm("emulate_nisv_ldst", "N")
        r = self.h.run("tier", "macos", "basic", OMVM_FAIRPLAY="0")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("kvm.emulate_nisv_ldst is N", r.stderr)
        self.assertEqual(self.h.state("macos"), "running")
        self.assertNotIn("virsh shutdown", self.h.calls())
        self.assertIn("identity=on", self.h.domain_path("macos").read_text())
        # With the switch on the same call goes through: the refusal above was the gate.
        self.h.set_kvm("emulate_nisv_ldst", "Y")
        r = self.h.run("tier", "macos", "basic", OMVM_FAIRPLAY="0")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.h.state("macos"), "running")
        self.assertNotIn("identity=on", self.h.domain_path("macos").read_text())

    def test_gui_and_setup_fail_before_qemu(self):
        self.h.set_kvm("emulate_nisv_ldst", "N")
        r = self.h.run("gui", "macos")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("kvm.emulate_nisv_ldst is N", r.stderr)
        self.assertNotIn("vm-run.sh", self.h.calls())
        # setup: past its earlier checks (a restored bundle exists), the switch stops it.
        (self.h.images / (hz.BUNDLE.rsplit("-v", 1)[0] + "-restore")).mkdir(parents=True)
        r = self.h.run("setup", OMVM_GUEST_USER="testuser")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("kvm.emulate_nisv_ldst is N", r.stderr)
        # With the switch on both get past the gate.
        self.h.set_kvm("emulate_nisv_ldst", "Y")
        r = self.h.run("gui", "macos")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("vm-run.sh", self.h.calls())
        r = self.h.run("setup", OMVM_GUEST_USER="testuser")
        self.assertNotIn("kvm.emulate_nisv_ldst", r.stderr)
        self.assertNotIn("no restored bundle", r.stderr)

    def test_virt_start_with_both_on(self):
        r = self.h.run("start", "macos")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.h.state("macos"), "running")

    def test_kernel_from_before_the_pauth_switch_starts_guests(self):
        # The README's kernel (vmapple/kvm-macos-guest at 5cff73a) and an older
        # omvm's side kernel have kvm.emulate_nisv_ldst but no kvm.apple_pauth.
        self.h.set_kvm("apple_pauth", None)
        r = self.h.run("start", "macos")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.h.state("macos"), "running")

    def test_throwaway_run_and_start_fail_before_qemu(self):
        self.h.set_kvm("apple_pauth", None)
        self.h.set_kvm("emulate_nisv_ldst", None)
        r = self.h.run("run", "--", "true")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("macOS-guest KVM patches missing", r.stderr)
        r = self.h.run("start", "scratch", hz.BUNDLE)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("macOS-guest KVM patches missing", r.stderr)
        self.assertNotIn("vm-job.sh", self.h.calls())
        self.assertNotIn("vm-run.sh", self.h.calls())


if __name__ == "__main__":
    unittest.main()
