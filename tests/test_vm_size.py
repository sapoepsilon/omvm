#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Host-derived guest size (share/vm-size.py).

- Unset CPUS/RAM/RAM_GIB: the default follows host RAM and CPUs (8 GB Air vs
  64 GB M1 Max), in vm-size.py, `omvm virt`'s libvirt XML, the vm-run path
  and libvirt-domain.py's own fallback.
- Explicit overrides are used exactly as given, with a warning past the host.
- RAM takes only what QEMU's -m reads the same way; RAM and RAM_GIB that
  disagree stop instead of sizing `omvm run` and `omvm virt` differently.
"""
import builtins
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
SHARE = ROOT / "share"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


vs = load("omvm_vm_size", SHARE / "vm-size.py")

KIB = 1024 * 1024
# What MemTotal reports on real machines: a little under the installed RAM.
AIR_8GB_KIB = int(7.6 * KIB)
AIR_16GB_KIB = int(15.4 * KIB)
MAX_64GB_KIB = int(62.8 * KIB)


def fake_share(base: Path, mem_kib: int, ncpu: int) -> Path:
    """A copy of share/ whose vm-size.py reports a fake host (MemTotal, CPUs)."""
    share = base / "share"
    share.mkdir()
    for f in SHARE.iterdir():
        if f.name != "vm-size.py":
            (share / f.name).symlink_to(f)
    meminfo = base / "meminfo"
    meminfo.write_text(f"MemTotal:       {mem_kib} kB\nMemFree:        1024 kB\n")
    (share / "vm-size.py").write_text(textwrap.dedent(f"""\
        import runpy, sys
        sys.argv = [{str(SHARE / 'vm-size.py')!r}, *sys.argv[1:2], "--meminfo", {str(meminfo)!r},
                    "--cpus", "{ncpu}", *sys.argv[2:]]
        runpy.run_path(sys.argv[0], run_name="__main__")
    """))
    return share


sys.path.insert(0, str(Path(__file__).resolve().parent))
import omvm_harness as hz  # noqa: E402
from omvm_harness import omvm_lib  # noqa: E402  (bin/omvm's definitions, for `source`)


class DefaultSizePolicyTests(unittest.TestCase):
    def test_low_ram_host_gets_half_ram_and_spare_cores(self):
        # 8 GB / 8-core M1 or M2 Air: 4 GiB (the floor, half of 8), 6 vCPUs.
        self.assertEqual(vs.default_size(AIR_8GB_KIB, 8), (6, 4))
        # 16 GB Air: half its RAM.
        self.assertEqual(vs.default_size(AIR_16GB_KIB, 8), (6, 8))

    def test_large_host_keeps_previous_default(self):
        # 64 GB / 10-core M1 Max: the old 8 vCPU / 16 GiB, unchanged.
        self.assertEqual(vs.default_size(MAX_64GB_KIB, 10), (8, 16))
        # Bigger still: capped, never more than before.
        self.assertEqual(vs.default_size(128 * KIB, 20), (8, 16))

    def test_floor_and_small_core_counts(self):
        self.assertEqual(vs.default_ram_gib(6 * KIB), vs.RAM_FLOOR_GIB)
        self.assertEqual(vs.default_ram_gib(None), vs.RAM_FLOOR_GIB)
        self.assertEqual(vs.default_cpus(4), 2)
        self.assertEqual(vs.default_cpus(2), 1)
        self.assertEqual(vs.default_cpus(1), 1)
        for n in range(1, 33):
            self.assertLess(vs.default_cpus(n), max(n, 2), n)   # always leaves a core (n > 1)

    def test_floor_never_takes_the_whole_of_a_tiny_host(self):
        # The 4 GiB floor leaves the host at least 2 GiB; below that the guest
        # gets half (macOS may not boot, and `check` says so).
        for host_gib, want in ((1, 1), (2, 1), (3, 1), (4, 2), (5, 3), (6, 4), (8, 4)):
            with self.subTest(host_gib=host_gib):
                self.assertEqual(vs.default_ram_gib(int((host_gib - 0.2) * KIB)), want)
                if host_gib >= 3:
                    self.assertLessEqual(vs.default_ram_gib(int((host_gib - 0.2) * KIB)), host_gib - 2)
        msgs = vs.warnings("", "", int(3.8 * KIB), 4, "")
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("below the 4 GiB macOS needs", msgs[0])
        self.assertEqual(vs.warnings("", "", AIR_8GB_KIB, 8, ""), [])
        # An explicit size gets only the past-host warning, not the floor one.
        self.assertNotIn("macOS needs", " ".join(vs.warnings("", "4G", int(3.8 * KIB), 4, "")))

    def test_half_of_installed_ram_above_the_floor(self):
        # Half of the installed RAM: MemTotal rounded up to whole GiB, since the
        # kernel reports a little less than is installed (firmware/GPU carve-outs).
        for gib in range(8, 129, 4):
            for reported in (gib * KIB, int((gib - 0.6) * KIB), gib * KIB - 1):
                with self.subTest(installed=gib, memtotal_kib=reported):
                    ram = vs.default_ram_gib(reported)
                    self.assertEqual(ram, max(vs.RAM_FLOOR_GIB, min(vs.RAM_CAP_GIB, gib // 2)))
                    self.assertGreaterEqual(ram, vs.RAM_FLOOR_GIB)

    def test_fractional_memtotal_rounds_up_to_the_installed_size(self):
        self.assertEqual(vs.default_ram_gib(int(15.4 * KIB)), 8)    # 16 GB Mac
        self.assertEqual(vs.default_ram_gib(int(7.6 * KIB)), 4)     # 8 GB Mac
        self.assertEqual(vs.default_ram_gib(int(23.4 * KIB)), 12)   # 24 GB Mac
        self.assertEqual(vs.default_ram_gib(int(31.3 * KIB)), 16)   # 32 GB: the cap
        self.assertEqual(vs.default_ram_gib(int(62.8 * KIB)), 16)
        self.assertEqual(vs.host_mem_gib(16 * KIB), 16)
        self.assertEqual(vs.host_mem_gib(16 * KIB + 1), 17)

    def test_parse_ram(self):
        # RAM goes verbatim to QEMU's -m: a bare number is MiB; one K/M/G/T
        # suffix in either case. Nothing -m rejects or reads differently.
        self.assertEqual(vs.parse_ram_gib("16G"), 16)
        self.assertEqual(vs.parse_ram_gib("16g"), 16)
        self.assertEqual(vs.parse_ram_gib("16384"), 16)
        self.assertEqual(vs.parse_ram_gib("16"), 16 / 1024)
        self.assertEqual(vs.parse_ram_gib("16", bare="g"), 16)
        self.assertEqual(vs.parse_ram_gib("1.5G"), 1.5)
        self.assertEqual(vs.parse_ram_gib("6144M"), 6)
        self.assertEqual(vs.parse_ram_gib("1T"), 1024)
        self.assertEqual(vs.parse_ram_gib("4194304K"), 4)
        for bad in ("lots", "", None, "0", "0G", "-4G", "16 X", "G",
                    # -m rejects these, or (16B: bytes) reads them differently:
                    "8GiB", "16iB", "16B", "16GB", "16 G", " 16G", "16G ", "+16G", "0x10G", "1_6G", "16P",
                    "\u0661\u0666G"):
            with self.subTest(bad=bad):
                self.assertIsNone(vs.parse_ram_gib(bad))

    def test_parse_cpus_and_whole_gib(self):
        self.assertEqual(vs.parse_cpus("6"), 6)
        self.assertEqual(vs.parse_ram_gib_whole("16"), 16)
        for bad in ("0", "-1", "x", "", None, "1.5", "08"):
            with self.subTest(bad=bad):
                self.assertIsNone(vs.parse_cpus(bad))
                self.assertIsNone(vs.parse_ram_gib_whole(bad))

    def test_resolve(self):
        # Unset: the host default, RAM given to QEMU as whole GiB.
        self.assertEqual(vs.resolve("", "", "", AIR_8GB_KIB, 8), (6, "4G", 4))
        self.assertEqual(vs.resolve("", "", "", MAX_64GB_KIB, 10), (8, "16G", 16))
        # RAM sets RAM_GIB (rounded up), and the reverse.
        self.assertEqual(vs.resolve("2", "6144M", "", AIR_8GB_KIB, 8), (2, "6144M", 6))
        self.assertEqual(vs.resolve("", "16G", "", AIR_8GB_KIB, 8), (6, "16G", 16))
        self.assertEqual(vs.resolve("", "6000M", "", AIR_8GB_KIB, 8), (6, "6000M", 6))
        self.assertEqual(vs.resolve("", "", "12", AIR_8GB_KIB, 8), (6, "12G", 12))
        # Both given and the same size: used as given (RAM_GIB is RAM rounded up).
        self.assertEqual(vs.resolve("", "8G", "8", AIR_8GB_KIB, 8), (6, "8G", 8))
        self.assertEqual(vs.resolve("", "6000M", "6", AIR_8GB_KIB, 8), (6, "6000M", 6))
        # Both given and different: `omvm run` and `omvm virt` would size the
        # guest differently, so neither wins.
        for ram, ram_gib in (("8G", "10"), ("8G", "64"), ("6000M", "5"), ("16384", "8")):
            with self.subTest(ram=ram, ram_gib=ram_gib):
                self.assertIsNone(vs.resolve("", ram, ram_gib, AIR_8GB_KIB, 8))
                self.assertIn("disagree", vs.ram_mismatch(ram, ram_gib))
        # Below 1 GiB: a GiB size read as MiB (RAM=16 is 16 MiB), refused.
        for ram in ("16", "512", "1023M", "0.5G", "1048575K"):
            with self.subTest(ram=ram):
                self.assertIsNone(vs.resolve("", ram, "", AIR_8GB_KIB, 8))
        self.assertEqual(vs.resolve("", "1024", "", AIR_8GB_KIB, 8), (6, "1024", 1))
        # Not a size: None.
        for cpus, ram, ram_gib in (("0", "", ""), ("x", "", ""), ("", "abc", ""), ("", "0", ""),
                                   ("", "", "0"), ("", "", "-2"), ("", "", "4G"), ("", "8G", "abc"),
                                   ("", "8GiB", ""), ("", "16 G", ""), ("", "16B", "")):
            with self.subTest(cpus=cpus, ram=ram, ram_gib=ram_gib):
                self.assertIsNone(vs.resolve(cpus, ram, ram_gib, AIR_8GB_KIB, 8))

    def test_override_warnings(self):
        self.assertEqual(vs.warnings("6", "4G", AIR_8GB_KIB, 8, "4"), [])
        msgs = vs.warnings("12", "16G", AIR_8GB_KIB, 8, "16")
        self.assertEqual(len(msgs), 3, msgs)
        self.assertTrue(msgs[0].startswith("CPUS=12 is more than this host's 8 CPUs"), msgs)
        self.assertTrue(msgs[1].startswith("RAM=16G is more than this host's 7.6 GiB"), msgs)
        self.assertTrue(msgs[2].startswith("RAM_GIB=16 is more than"), msgs)
        self.assertEqual(vs.warnings("", "", AIR_8GB_KIB, 8, ""), [])
        self.assertEqual(vs.warnings("8", "16G", MAX_64GB_KIB, 10, "16"), [])
        msgs = vs.warnings("", "8G", MAX_64GB_KIB, 10, "10")
        self.assertEqual(len(msgs), 1, msgs)
        self.assertTrue(msgs[0].startswith("RAM=8G and RAM_GIB=10 disagree"), msgs)

    def test_small_explicit_sizes_warn(self):
        msgs = vs.warnings("", "16", AIR_8GB_KIB, 8, "")
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("RAM=16 is 16 MiB, below 1 GiB", msgs[0])
        self.assertIn("did you mean 16G?", msgs[0])
        for ram, ram_gib, want in (("2G", "", "RAM=2G is below the 4 GiB macOS needs"),
                                   ("", "2", "RAM_GIB=2 is below the 4 GiB macOS needs")):
            with self.subTest(ram=ram, ram_gib=ram_gib):
                msgs = vs.warnings("", ram, AIR_8GB_KIB, 8, ram_gib)
                self.assertEqual(len(msgs), 1, msgs)
                self.assertTrue(msgs[0].startswith(want), msgs)

    def test_resolve_reason_names_the_setting(self):
        for cpus, ram, ram_gib, want in (("x", "", "", "CPUS=x is not a positive number of vCPUs"),
                                         ("", "abc", "", "RAM=abc is not a size"),
                                         ("", "", "4G", "RAM_GIB=4G is not a size"),
                                         ("", "8G", "abc", "RAM_GIB=abc is not a size"),
                                         ("", "16", "", "RAM=16 is 16 MiB, below 1 GiB"),
                                         ("", "8G", "10", "RAM=8G and RAM_GIB=10 disagree")):
            with self.subTest(cpus=cpus, ram=ram, ram_gib=ram_gib):
                size, why = vs.resolve_reason(cpus, ram, ram_gib, AIR_8GB_KIB, 8)
                self.assertIsNone(size)
                self.assertTrue(why.startswith(want), why)
        self.assertEqual(vs.resolve_reason("", "", "", AIR_8GB_KIB, 8), ((6, "4G", 4), None))

    def test_host_cpus_is_the_online_count_not_the_affinity(self):
        # A caller pinned to fewer CPUs (taskset, systemd CPUAffinity=) still
        # gets the host's default guest.
        with patch.object(os, "cpu_count", return_value=10), \
             patch.object(os, "sched_getaffinity", create=True, return_value={0, 1}):
            self.assertEqual(vs.host_cpus(), 10)
        with patch.object(os, "cpu_count", return_value=None):
            self.assertEqual(vs.host_cpus(), 1)

    def test_invalid_overrides_warn(self):
        for cpus, ram, ram_gib, want in (("0", "", "", "CPUS=0 is not a positive number"),
                                         ("-2", "", "", "CPUS=-2 is not a positive number"),
                                         ("x", "", "", "CPUS=x is not a positive number"),
                                         ("", "abc", "", "RAM=abc is not a size"),
                                         ("", "0", "", "RAM=0 is not a size"),
                                         ("", "-4G", "", "RAM=-4G is not a size"),
                                         ("", "", "0", "RAM_GIB=0 is not a size"),
                                         ("", "", "4G", "RAM_GIB=4G is not a size")):
            with self.subTest(cpus=cpus, ram=ram, ram_gib=ram_gib):
                msgs = vs.warnings(cpus, ram, AIR_8GB_KIB, 8, ram_gib)
                self.assertEqual(len(msgs), 1, msgs)
                self.assertTrue(msgs[0].startswith(want), msgs)


class CliTests(unittest.TestCase):
    def run_cli(self, *args, mem_kib=AIR_8GB_KIB, ncpu=8):
        with tempfile.TemporaryDirectory() as td:
            mi = Path(td) / "meminfo"
            mi.write_text(f"MemTotal:       {mem_kib} kB\n")
            return subprocess.run(
                [sys.executable, "-I", str(SHARE / "vm-size.py"), args[0], "--meminfo", str(mi),
                 "--cpus", str(ncpu), *args[1:]],
                capture_output=True, text=True)

    def test_defaults(self):
        self.assertEqual(self.run_cli("defaults").stdout.split(), ["6", "4"])
        self.assertEqual(self.run_cli("defaults", mem_kib=MAX_64GB_KIB, ncpu=10).stdout.split(), ["8", "16"])

    def test_check_warns_but_succeeds(self):
        r = self.run_cli("check", "16", "32G", "")
        self.assertEqual(r.returncode, 0)
        self.assertIn("CPUS=16", r.stdout)
        self.assertIn("RAM=32G", r.stdout)
        r = self.run_cli("check", "", "", "")
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_bad_usage(self):
        r = subprocess.run([sys.executable, "-I", str(SHARE / "vm-size.py"), "nope"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 64)
        for bad in ("x", "0", "-3"):
            with self.subTest(cpus=bad):
                r = subprocess.run([sys.executable, "-I", str(SHARE / "vm-size.py"), "defaults", "--cpus", bad],
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 64)
                self.assertIn("--cpus needs a positive number", r.stderr)
                self.assertNotIn("Traceback", r.stderr)

    def test_resolve_cli(self):
        r = self.run_cli("resolve", "", "", "")
        self.assertEqual((r.returncode, r.stdout.split()), (0, ["6", "4G", "4"]))
        r = self.run_cli("resolve", "", "16384", "")
        self.assertEqual((r.returncode, r.stdout.split()), (0, ["6", "16384", "16"]))
        for bad in (("0", "", ""), ("", "abc", ""), ("", "", "0"), ("-1", "", ""), ("", "-8G", ""),
                    ("", "16 G", ""), ("", "8GiB", "")):
            with self.subTest(args=bad):
                r = self.run_cli("resolve", *bad)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(r.stdout, "")
        r = self.run_cli("resolve", "", "8G", "64")
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertIn("RAM=8G and RAM_GIB=64 disagree", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        # Every refusal says why on stderr.
        for bad, want in ((("x", "", ""), "CPUS=x is not a positive number"),
                          (("", "abc", ""), "RAM=abc is not a size"),
                          (("", "", "0"), "RAM_GIB=0 is not a size"),
                          (("", "16", ""), "RAM=16 is 16 MiB, below 1 GiB")):
            with self.subTest(args=bad):
                r = self.run_cli("resolve", *bad)
                self.assertEqual((r.returncode, r.stdout), (1, ""))
                self.assertIn(want, r.stderr)
                self.assertNotIn("Traceback", r.stderr)

    def test_check_warns_on_invalid_values_and_still_succeeds(self):
        r = self.run_cli("check", "0", "abc", "0")
        self.assertEqual(r.returncode, 0)
        self.assertIn("CPUS=0 is not a positive number", r.stdout)
        self.assertIn("RAM=abc is not a size", r.stdout)
        self.assertIn("RAM_GIB=0 is not a size", r.stdout)


class LibvirtDomainFallbackTests(unittest.TestCase):
    """libvirt-domain.py with no size arguments, run in-process on a fake host
    (its CPUs from os.cpu_count, its RAM from /proc/meminfo), in an
    environment of its own: nothing from the developer's (OMVM_TIER,
    OMVM_APPLE_SERVICES, ...) reaches it."""

    def fallback(self, mem_kib, ncpu, argv_size=()):
        with tempfile.TemporaryDirectory() as td:
            vmdir = Path(td) / "vm"
            vmdir.mkdir()
            meminfo = Path(td) / "meminfo"
            meminfo.write_text(f"MemTotal:       {mem_kib} kB\nMemFree:        1024 kB\n")
            real_open = builtins.open

            def fake_open(file, *a, **kw):
                if file == "/proc/meminfo":
                    file = meminfo
                return real_open(file, *a, **kw)

            out = io.StringIO()
            argv = [str(SHARE / "libvirt-domain.py"), "fallback", str(vmdir),
                    "/usr/lib/qemu-vmapple/qemu-system-aarch64", str(Path(td) / "AVPBooter.test.bin"),
                    "1234", "2222", *argv_size]
            with patch.object(sys, "argv", argv), \
                 patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(Path(td) / "run"), "OMVM_TIER": "basic",
                                         "HOME": td}, clear=True), \
                 patch.object(os, "cpu_count", return_value=ncpu), \
                 patch.object(builtins, "open", fake_open), \
                 contextlib.redirect_stdout(out):
                runpy.run_path(argv[0], run_name="__main__")
            root = ET.fromstring(out.getvalue())
            return root.findtext("vcpu"), root.findtext("memory"), root.find("memory").get("unit")

    def test_no_size_arguments_use_the_host_default_not_16_gib(self):
        self.assertEqual(self.fallback(MAX_64GB_KIB, 10), ("8", "16", "GiB"))
        self.assertEqual(self.fallback(AIR_8GB_KIB, 8), ("6", "4", "GiB"))
        self.assertEqual(self.fallback(AIR_16GB_KIB, 8), ("6", "8", "GiB"))
        # CPUS alone: RAM still from the host.
        self.assertEqual(self.fallback(AIR_8GB_KIB, 8, ("3",)), ("3", "4", "GiB"))

    def test_fallback_ignores_the_developer_environment(self):
        with patch.dict(os.environ, {"OMVM_APPLE_SERVICES": "1", "OMVM_TIER": "apple-services",
                                     "OMVM_KEEP_MAC": "zz"}):
            self.assertEqual(self.fallback(AIR_8GB_KIB, 8), ("6", "4", "GiB"))

    def test_zero_or_non_numeric_size_is_refused(self):
        for cpus, ram in (("0", "4"), ("4", "0"), ("x", "4"), ("4", "4G"), ("-1", "4")):
            with self.subTest(cpus=cpus, ram=ram), tempfile.TemporaryDirectory() as td:
                vmdir = Path(td) / "vm"
                vmdir.mkdir()
                r = subprocess.run(
                    [sys.executable, str(SHARE / "libvirt-domain.py"), "sizevm", str(vmdir),
                     "/usr/lib/qemu-vmapple/qemu-system-aarch64", str(Path(td) / "AVPBooter.test.bin"),
                     "1234", "2222", cpus, ram],
                    env={"PATH": os.environ.get("PATH", os.defpath), "HOME": td,
                         "XDG_RUNTIME_DIR": str(Path(td) / "run"), "OMVM_TIER": "basic"},
                    capture_output=True, text=True)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("must be a positive number", r.stderr)
                self.assertEqual(r.stdout, "")
                self.assertFalse((vmdir / "mac_wifi0").exists())


class OmvmVirtSizeTests(unittest.TestCase):
    """`omvm virt` end to end on a fake host size, through the omvm_harness
    wrapper (stubbed virsh/git/systemctl/cp, root PATH reset neutralised)."""

    def virt(self, base: Path, mem_kib, ncpu, extra_env=None, args=()):
        h = hz.OmvmEnv(base, board=hz.J314C)
        res = h.run("virt", "sizevm", hz.BUNDLE, "--mode", "remote", *args,
                    OMVM_SHARE=str(fake_share(base, mem_kib, ncpu)), OMVM_FAIRPLAY="0", **(extra_env or {}))
        xml = h.domain_xml("sizevm") if h.domain_path("sizevm").exists() else ""
        return res, xml

    def size_of(self, xml):
        root = ET.fromstring(xml)
        return root.findtext("vcpu"), root.findtext("memory"), root.find("memory").get("unit")

    def test_unset_on_low_ram_host(self):
        with tempfile.TemporaryDirectory() as td:
            res, xml = self.virt(Path(td), AIR_8GB_KIB, 8)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(self.size_of(xml), ("6", "4", "GiB"))
            self.assertNotIn("more than this host", res.stdout)

    def test_unset_on_large_host(self):
        with tempfile.TemporaryDirectory() as td:
            res, xml = self.virt(Path(td), MAX_64GB_KIB, 10)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(self.size_of(xml), ("8", "16", "GiB"))

    def test_explicit_override_is_kept_and_warned_past_host(self):
        with tempfile.TemporaryDirectory() as td:
            res, xml = self.virt(Path(td), AIR_8GB_KIB, 8, {"CPUS": "10", "RAM_GIB": "12"})
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(self.size_of(xml), ("10", "12", "GiB"))
            self.assertIn("CPUS=10 is more than this host's 8 CPUs", res.stdout)
            self.assertIn("RAM_GIB=12 is more than this host's 7.6 GiB", res.stdout)
        with tempfile.TemporaryDirectory() as td:
            res, xml = self.virt(Path(td), MAX_64GB_KIB, 10, {"CPUS": "4", "RAM_GIB": "24"})
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(self.size_of(xml), ("4", "24", "GiB"))
            self.assertNotIn("more than this host", res.stdout)


    def test_ram_alone_sizes_the_libvirt_domain(self):
        # RAM (vm-run style) sizes omvm virt too: 16G is 16 GiB, not the host default.
        with tempfile.TemporaryDirectory() as td:
            res, xml = self.virt(Path(td), AIR_8GB_KIB, 8, {"RAM": "16G"})
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(self.size_of(xml), ("6", "16", "GiB"))
            self.assertIn("RAM=16G is more than this host's 7.6 GiB", res.stdout)

    def test_invalid_size_stops_and_leaves_no_half_made_vm(self):
        # guest_size runs after the disk is cloned: a failure there removes
        # what this run made for the new VM (OMVM_FRESH).
        for extra in ({"CPUS": "0"}, {"RAM": "abc"}, {"RAM_GIB": "0"}, {"RAM": "16GiB"},
                      {"RAM": "8G", "RAM_GIB": "64"}):
            with self.subTest(**extra), tempfile.TemporaryDirectory() as td:
                res, xml = self.virt(Path(td), AIR_8GB_KIB, 8, extra)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("invalid guest size", res.stderr)
                self.assertEqual(xml, "")
                self.assertFalse((Path(td) / "data" / "images" / "vms" / "sizevm").exists())


class GuestSizeShellTests(unittest.TestCase):
    """guest_size in bin/omvm: what run/start/gui/setup hand to vm-run.sh."""

    def guest_size(self, mem_kib, ncpu, **env_extra):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": td,
                   "OMVM_DATA": str(base / "data"), "OMVM_SHARE": str(fake_share(base, mem_kib, ncpu)),
                   **env_extra}
            probe = f'source "{omvm_lib(base)}"\nguest_size\necho "SIZE $G_CPUS $G_RAM $G_RAM_GIB"\n'
            r = subprocess.run(["bash", "-c", probe], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            line = [l for l in r.stdout.splitlines() if l.startswith("SIZE ")][-1]
            return line.split()[1:], r.stdout

    def test_unset_low_and_large_host(self):
        self.assertEqual(self.guest_size(AIR_8GB_KIB, 8)[0], ["6", "4G", "4"])
        self.assertEqual(self.guest_size(MAX_64GB_KIB, 10)[0], ["8", "16G", "16"])

    def test_explicit_ram_string_passes_through_and_sets_ram_gib(self):
        size, out = self.guest_size(AIR_8GB_KIB, 8, CPUS="2", RAM="6144M")
        self.assertEqual(size, ["2", "6144M", "6"])
        self.assertNotIn("more than this host", out)
        size, out = self.guest_size(AIR_8GB_KIB, 8, RAM="16G")
        self.assertEqual(size, ["6", "16G", "16"])
        self.assertIn("RAM=16G is more than this host's 7.6 GiB", out)
        # A bare number is MiB, as QEMU's -m reads it.
        self.assertEqual(self.guest_size(MAX_64GB_KIB, 10, RAM="8192")[0], ["8", "8192", "8"])
        # RAM_GIB alone sizes QEMU's -m too.
        self.assertEqual(self.guest_size(MAX_64GB_KIB, 10, RAM_GIB="12")[0], ["8", "12G", "12"])

    def test_doctor_reports_the_resolved_size(self):
        for extra, want in (({"RAM": "16G"}, "guest size: 6 vCPUs, 16 GiB RAM"),
                            ({}, "guest size: 6 vCPUs, 4 GiB RAM"),
                            ({"RAM_GIB": "6", "CPUS": "2"}, "guest size: 2 vCPUs, 6 GiB RAM"),
                            ({"RAM": "8G", "RAM_GIB": "64"}, "invalid guest size")):
            with self.subTest(**extra), tempfile.TemporaryDirectory() as td:
                base = Path(td)
                h = hz.OmvmEnv(base, board=hz.J314C)
                r = h.run("doctor", OMVM_SHARE=str(fake_share(base, AIR_8GB_KIB, 8)), **extra)
                self.assertIn(r.returncode, (0, 1), r.stdout + r.stderr)
                self.assertIn(want, r.stdout + r.stderr)

    def test_invalid_sizes_stop(self):
        for extra in ({"CPUS": "0"}, {"CPUS": "many"}, {"RAM": "abc"}, {"RAM": "0G"}, {"RAM_GIB": "0"},
                      {"RAM_GIB": "-4"}, {"RAM": "16 G"}, {"RAM": "16GiB"}, {"RAM": "16B"},
                      {"RAM": "8G", "RAM_GIB": "64"}):
            with self.subTest(**extra), tempfile.TemporaryDirectory() as td:
                base = Path(td)
                env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": td,
                       "OMVM_DATA": str(base / "data"), "OMVM_SHARE": str(fake_share(base, AIR_8GB_KIB, 8)),
                       **extra}
                probe = f'source "{omvm_lib(base)}"\nguest_size\necho "SIZE $G_CPUS $G_RAM $G_RAM_GIB"\n'
                r = subprocess.run(["bash", "-c", probe], env=env, capture_output=True, text=True)
                self.assertNotEqual(r.returncode, 0)
                self.assertNotIn("SIZE", r.stdout)
                self.assertIn("invalid guest size", r.stderr)


if __name__ == "__main__":
    unittest.main()
