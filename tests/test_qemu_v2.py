#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""share/qemu-v2.sh, the QEMU_BIN wrapper for throwaway boots of a
factory-model (v2) guest: apple-vendor-cap on both disks, identity properties
only in the apple-services tier and only on the first -machine, a validated
serial, and QEMU's -L bundle directory added when the launcher gave none."""
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "share" / "qemu-v2.sh"
SAMPLE = [
    "-machine", "vmapple,uuid=1234",
    "-device", "vmapple-virtio-blk-pci,variant=aux,drive=aux",
    "-device", "vmapple-virtio-blk-pci,variant=root,drive=root",
]


class QemuV2WrapperTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)
        # A fake QEMU that prints its argv, one per line.
        self.qemu = self.base / "build" / "qemu-system-aarch64"
        self.qemu.parent.mkdir()
        self.qemu.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$@\"\n")
        self.qemu.chmod(self.qemu.stat().st_mode | stat.S_IEXEC)
        self.bundle = self.qemu.parent / "qemu-bundle" / "usr" / "local" / "share" / "qemu"

    def tearDown(self):
        self._td.cleanup()

    def run_wrapper(self, args=SAMPLE, **env):
        e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "OMVM_V2_QEMU": str(self.qemu)}
        e.update(env)
        return subprocess.run([str(WRAPPER), *args], env=e, capture_output=True, text=True)

    def lines(self, r):
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.splitlines()

    def test_basic_tier_adds_only_the_vendor_capability(self):
        for env in ({"OMVM_V2_IDENTITY": "0"}, {}, {"OMVM_V2_IDENTITY": "0", "OMVM_V2_SERIAL": "ZABC"}):
            with self.subTest(env=env):
                out = self.lines(self.run_wrapper(**env))
                self.assertEqual(out[out.index("-machine") + 1], "vmapple,uuid=1234")
                self.assertIn("vmapple-virtio-blk-pci,variant=aux,drive=aux,apple-vendor-cap=on", out)
                self.assertIn("vmapple-virtio-blk-pci,variant=root,drive=root,apple-vendor-cap=on", out)
                self.assertNotIn("identity=on", "\n".join(out))
                self.assertNotIn("serial=", "\n".join(out))

    def test_vendor_capability_is_on_exactly_once(self):
        for given, want in (
            ("vmapple-virtio-blk-pci,variant=aux,apple-vendor-cap=on,drive=aux",
             "vmapple-virtio-blk-pci,variant=aux,apple-vendor-cap=on,drive=aux"),
            # =off panics a v2 guest: replaced in place.
            ("vmapple-virtio-blk-pci,variant=aux,apple-vendor-cap=off,drive=aux",
             "vmapple-virtio-blk-pci,variant=aux,apple-vendor-cap=on,drive=aux"),
            ("vmapple-virtio-blk-pci,apple-vendor-cap=on,variant=aux,apple-vendor-cap=off",
             "vmapple-virtio-blk-pci,apple-vendor-cap=on,variant=aux"),
            # A bare device, with no properties, gets it too.
            ("vmapple-virtio-blk-pci", "vmapple-virtio-blk-pci,apple-vendor-cap=on"),
        ):
            with self.subTest(given=given):
                r = self.run_wrapper(["-device", given], OMVM_V2_IDENTITY="0")
                self.assertEqual(self.lines(r), ["-device", want])
                self.assertEqual("replaced by apple-vendor-cap=on" in r.stderr, "=off" in given)
        # Other devices are left alone.
        out = self.lines(self.run_wrapper(["-device", "virtio-blk-pci,drive=x"], OMVM_V2_IDENTITY="0"))
        self.assertEqual(out, ["-device", "virtio-blk-pci,drive=x"])

    def test_apple_services_tier_identity_on_the_first_machine_only(self):
        args = SAMPLE + ["-machine", "aux-ram-share=on"]
        out = self.lines(self.run_wrapper(args, OMVM_V2_IDENTITY="1", OMVM_V2_SERIAL="ZABCDEF123"))
        machines = [out[i + 1] for i, a in enumerate(out) if a == "-machine"]
        self.assertEqual(machines, ["vmapple,uuid=1234,identity=on,serial=ZABCDEF123", "aux-ram-share=on"])
        self.assertEqual(out.count("vmapple-virtio-blk-pci,variant=root,drive=root,apple-vendor-cap=on"), 1)

    def test_identity_on_short_and_long_machine_options(self):
        for opt in ("-M", "--machine"):
            with self.subTest(opt=opt):
                args = [opt, "vmapple,uuid=1234"] + SAMPLE[2:]
                out = self.lines(self.run_wrapper(args, OMVM_V2_IDENTITY="1", OMVM_V2_SERIAL="ZABC"))
                self.assertEqual(out[out.index(opt) + 1], "vmapple,uuid=1234,identity=on,serial=ZABC")

    def test_identity_without_a_machine_argument_refuses_to_start(self):
        # Nothing to patch: QEMU must not boot the guest without its identity.
        for args in (SAMPLE[2:], SAMPLE[2:] + ["-machine"]):
            with self.subTest(args=args):
                r = self.run_wrapper(args, OMVM_V2_IDENTITY="1", OMVM_V2_SERIAL="ZABC")
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("no -machine argument", r.stderr)
                self.assertEqual(r.stdout, "")   # QEMU never ran
        # Basic tier patches no machine, so it needs none.
        self.lines(self.run_wrapper(SAMPLE[2:], OMVM_V2_IDENTITY="0"))

    def test_identity_switch_and_serial_are_validated(self):
        for env, msg in (({"OMVM_V2_IDENTITY": "yes"}, "OMVM_V2_IDENTITY must be 0 or 1"),
                         ({"OMVM_V2_IDENTITY": "2"}, "OMVM_V2_IDENTITY must be 0 or 1"),
                         ({"OMVM_V2_IDENTITY": "1"}, "OMVM_V2_SERIAL"),
                         ({"OMVM_V2_IDENTITY": "1", "OMVM_V2_SERIAL": "Z01,mlb=X"}, "invalid OMVM_V2_SERIAL"),
                         ({"OMVM_V2_IDENTITY": "1", "OMVM_V2_SERIAL": "z0123"}, "invalid OMVM_V2_SERIAL"),
                         ({"OMVM_V2_IDENTITY": "1", "OMVM_V2_SERIAL": "Z" * 21}, "invalid OMVM_V2_SERIAL")):
            with self.subTest(env=env):
                r = self.run_wrapper(**env)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(msg, r.stderr)
                self.assertEqual(r.stdout, "")   # QEMU never ran
        self.lines(self.run_wrapper(OMVM_V2_IDENTITY="1", OMVM_V2_SERIAL="Z" * 20))
        r = self.run_wrapper(OMVM_V2_QEMU="")
        self.assertNotEqual(r.returncode, 0)

    def test_bundle_dir_injected_only_when_absent(self):
        # No bundle directory beside QEMU: nothing to add.
        self.assertNotIn("-L", self.lines(self.run_wrapper(OMVM_V2_IDENTITY="0")))
        self.bundle.mkdir(parents=True)
        out = self.lines(self.run_wrapper(OMVM_V2_IDENTITY="0"))
        self.assertEqual(out[:2], ["-L", str(self.bundle)])
        self.assertEqual(out.count("-L"), 1)
        # The launcher's own -L wins.
        out = self.lines(self.run_wrapper(["-L", "/elsewhere"] + SAMPLE, OMVM_V2_IDENTITY="0"))
        self.assertEqual(out.count("-L"), 1)
        self.assertEqual(out[out.index("-L") + 1], "/elsewhere")


if __name__ == "__main__":
    unittest.main()
