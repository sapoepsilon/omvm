#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""share/vz-serial.py: the native serial of a factory-model (v2) restore.

Its exit status is what omvm's is_v2_bundle / vm_json_is_v2 decide on: 0 v2
(serial printed), 2 legacy v1, anything else (1) an unreadable vm.json, which
must never be taken for either and never end in a traceback.
"""
import base64
import json
import os
from pathlib import Path
import plistlib
import re
import importlib.util
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
VZ = ROOT / "share" / "vz-serial.py"
SERIAL_RE = re.compile(r"Z[012345679CDFGHJKLMNPQRTVWXY]{9}")

# Known answers from an independent implementation (C++ std::mt19937_64, the
# same generator Apple's VM service uses; the first and 10000th outputs for the
# default seed 5489 are the standard's own reference values), so a wrong
# constant in vz-serial.py's MT19937-64 or base-27 code cannot pass by
# agreeing with itself.
MT_SEED_5489_FIRST = 14514284786278117030
MT_SEED_5489_10000TH = 9981545732273789042   # [rand.predef] in the C++ standard
KNOWN_SERIALS = {123: "ZFDF6PXGVF", 0x1122334455667788: "ZGKRRMFKTV", 2 ** 64 - 1: "ZMQC973DMC"}


def load_vz():
    spec = importlib.util.spec_from_file_location("omvm_vz_serial", VZ)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def vm_json(version, ecid=0x1122334455667788, **override):
    d = {"hardwareModel": base64.b64encode(plistlib.dumps({"DataRepresentationVersion": version})).decode(),
         "machineId": base64.b64encode(plistlib.dumps({"ECID": ecid})).decode()}
    d.update(override)
    return json.dumps(d)


class VzSerialTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def run_vz(self, *args):
        return subprocess.run([sys.executable, "-I", str(VZ), *args], capture_output=True, text=True)

    def file(self, text, name="vm.json"):
        p = self.base / name
        p.write_text(text)
        return str(p)

    def test_v2_prints_the_serial_of_its_ecid(self):
        r = self.run_vz(self.file(vm_json(2, ecid=123)))
        self.assertEqual(r.returncode, 0, r.stderr)
        serial = r.stdout.strip()
        self.assertRegex(serial, SERIAL_RE)
        self.assertEqual(self.run_vz("--ecid", "123").stdout.strip(), serial)
        # A different ECID, a different serial.
        other = self.run_vz(self.file(vm_json(2, ecid=124), "b.json")).stdout.strip()
        self.assertRegex(other, SERIAL_RE)
        self.assertNotEqual(other, serial)
        # Later representation versions are v2 too.
        self.assertEqual(self.run_vz(self.file(vm_json(3, ecid=123), "c.json")).stdout.strip(), serial)

    def test_known_answers(self):
        vz = load_vz()
        gen = vz.mt19937_64(5489)
        self.assertEqual(next(gen), MT_SEED_5489_FIRST)
        for _ in range(9998):
            next(gen)
        self.assertEqual(next(gen), MT_SEED_5489_10000TH)
        for ecid, want in KNOWN_SERIALS.items():
            with self.subTest(ecid=ecid):
                self.assertEqual(vz.serial(ecid), want)
                r = self.run_vz("--ecid", str(ecid))
                self.assertEqual((r.returncode, r.stdout.strip()), (0, want), r.stderr)
                r = self.run_vz(self.file(vm_json(2, ecid=ecid), f"{ecid}.json"))
                self.assertEqual((r.returncode, r.stdout.strip()), (0, want), r.stderr)

    def test_v1_exits_2_without_a_serial(self):
        for version in (1, 0):
            with self.subTest(version=version):
                r = self.run_vz(self.file(vm_json(version)))
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertEqual(r.stdout, "")
                self.assertIn("legacy (v1) hardware model", r.stderr)

    def test_hardware_model_without_a_version_is_unreadable_not_legacy(self):
        # No (integer) DataRepresentationVersion: not a guess at v1, since
        # vm_json_is_v2 would then skip apple_vendor_cap for what may be v2.
        for label, model in (("empty plist", {}), ("other keys only", {"PlatformVersion": 2}),
                             ("string version", {"DataRepresentationVersion": "2"}),
                             ("bool version", {"DataRepresentationVersion": True})):
            with self.subTest(case=label):
                hw = base64.b64encode(plistlib.dumps(model)).decode()
                r = self.run_vz(self.file(json.dumps({"hardwareModel": hw, "machineId": "x"})))
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(r.stdout, "")
                self.assertIn("vz-serial.py: cannot read", r.stderr)
                self.assertNotIn("Traceback", r.stderr)

    def test_unreadable_vm_json_exits_1_without_traceback(self):
        cases = {
            "missing file": None,
            "not json": "{nope",
            "not an object": "[1, 2]",
            "no hardwareModel": json.dumps({"machineId": "AAAA"}),
            "bad base64": json.dumps({"hardwareModel": "!!!!", "machineId": "!!!!"}),
            "not a plist": json.dumps({"hardwareModel": base64.b64encode(b"hello").decode(), "machineId": ""}),
            "v2 without machineId": vm_json(2, machineId=None),
            "v2 machineId without ECID": vm_json(2, machineId=base64.b64encode(plistlib.dumps({})).decode()),
            "truncated XML hardwareModel": json.dumps({
                "hardwareModel": base64.b64encode(plistlib.dumps({"DataRepresentationVersion": 2})[:-20]).decode(),
                "machineId": ""}),
            "truncated XML machineId": vm_json(2, machineId=base64.b64encode(
                plistlib.dumps({"ECID": 123})[:-20]).decode()),
            "string ECID": vm_json(2, ecid="123"),
            "real ECID": vm_json(2, ecid=1.5),
            "zero ECID": vm_json(2, ecid=0),
            "negative ECID": vm_json(2, ecid=-5),
            "machineId plist not a dict": vm_json(2, machineId=base64.b64encode(plistlib.dumps([1])).decode()),
            "hardwareModel plist not a dict": json.dumps({
                "hardwareModel": base64.b64encode(plistlib.dumps("v2")).decode(), "machineId": ""}),
        }
        for label, text in cases.items():
            with self.subTest(case=label):
                path = str(self.base / "missing.json") if text is None else self.file(text, label.replace(" ", "_"))
                r = self.run_vz(path)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(r.stdout, "")
                self.assertIn("vz-serial.py: cannot read", r.stderr)
                self.assertNotIn("Traceback", r.stderr)
        if os.geteuid() != 0:
            p = self.file(vm_json(2), "locked.json")
            os.chmod(p, 0)
            r = self.run_vz(p)
            self.assertEqual(r.returncode, 1)
            self.assertNotIn("Traceback", r.stderr)

    def test_ecid_decimal_with_leading_zero_and_hex(self):
        ref = self.run_vz("--ecid", "123").stdout.strip()
        self.assertRegex(ref, SERIAL_RE)
        for given in ("0123", "000123", "0x7b", "0X7B", " 123 "):
            with self.subTest(ecid=given):
                r = self.run_vz("--ecid", given)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout.strip(), ref)
        big = 0x1122334455667788
        self.assertEqual(self.run_vz("--ecid", str(big)).stdout, self.run_vz("--ecid", hex(big)).stdout)
        for bad in ("abc", "0x", "12z", "", "0o17", "-5", "0x-5", "+5", "1_0", "0x1_0", "\u0663",
                    "1\u0663", "0", "0x0", str(2 ** 64), hex(2 ** 64), "1" * 26, "1 2", "0b101"):
            with self.subTest(bad=bad):
                r = self.run_vz("--ecid", bad)
                self.assertEqual(r.returncode, 64)
                self.assertIn("not an ECID", r.stderr)
                self.assertNotIn("Traceback", r.stderr)

    def test_usage(self):
        for args in ((), ("a", "b"), ("--ecid", "1", "2")):
            with self.subTest(args=args):
                self.assertEqual(self.run_vz(*args).returncode, 64)


if __name__ == "__main__":
    unittest.main()
