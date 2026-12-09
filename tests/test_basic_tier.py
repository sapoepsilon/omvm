#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""OMA-7 offline contract tests:
- Basic-tier VM profile (OMVM_TIER=basic, default) with zero SEP/UID1/FairPlay
  or OMVM_APPLE_QEMU dependencies, for both legacy v1 and factory-v2 bundles.
- Clean opt-in isolation for apple-services alpha tier.
- PR #3 fresh-install resilience under `set -euo pipefail`.
- Packaging dependency and systemd unit checks (PKGBUILD).
- Shell syntax (`bash -n`) and Python bytecode compilation (`py_compile`).
"""
import base64
import json
import os
from pathlib import Path
import plistlib
import py_compile
import re
import stat
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parent))
import omvm_harness as hz  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
QEMU_NS = "http://libvirt.org/schemas/domain/qemu/1.0"
OMVM_NS = "urn:omvm:domain:1"
Q = f"{{{QEMU_NS}}}"
O = f"{{{OMVM_NS}}}"
HEADLESS_ICD = "/usr/lib/mesa-honeykrisp-vmapple/headless/share/vulkan/icd.d/asahi_icd.aarch64.json"
WAYLAND_ICD = "/usr/lib/mesa-honeykrisp-vmapple/wayland/share/vulkan/icd.d/asahi_icd.aarch64.json"

FORBIDDEN_BASIC_XML_TOKENS = (
    "sep",
    "fairplay",
    "uid1",
    "identity=on",
    "omvm-apple-services",
    "omvm_mailbox",
    "id_selfdesc",
    "id_s3",
    "id_blen64",
    "id_bo4",
    "omvm_identity_",
    ",serial=",
    ",mlb=",
)


def assert_no_identity_tokens(tc, xml_text: str, *scrub_paths, what="Basic-tier XML"):
    """No SEP/UID1/FairPlay/identity token anywhere in the XML, after the test's
    own temporary paths (and HOME, XDG_RUNTIME_DIR) are replaced: a random temp
    name or a user name containing "sep" must not fail the check."""
    text = xml_text
    for p in sorted({str(p) for p in scrub_paths if p}, key=len, reverse=True):
        text = text.replace(p, "<PATH>")
    lower = text.lower()
    for token in FORBIDDEN_BASIC_XML_TOKENS:
        tc.assertNotIn(token, lower, f"{what} must not contain {token!r}")


def make_vm_json(version=1, ecid=0x1122334455667788):
    hw = base64.b64encode(plistlib.dumps({"DataRepresentationVersion": version})).decode()
    mid = base64.b64encode(plistlib.dumps({"ECID": ecid})).decode()
    return json.dumps({"hardwareModel": hw, "machineId": mid})


def write_executable(path: Path, body: str):
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def write_fake_provider(base: Path):
    base.mkdir(parents=True, exist_ok=True)
    for fname in ("chain.pem", "pub.pem", "root.pem"):
        (base / fname).write_text("dummy\n")
    provider = base / "identity-provider.json"
    provider.write_text(json.dumps({
        "certificate_chain": "chain.pem",
        "public_key": "pub.pem",
        "trust_root": "root.pem",
        "socket": "/run/omvm-identity/sep.sock",
    }))
    return provider


def parse_domain_xml(xml_text: str):
    root = ET.fromstring(xml_text)
    cmdline = root.find(f"{Q}commandline")
    args = [el.attrib["value"] for el in cmdline.findall(f"{Q}arg")] if cmdline is not None else []
    envs = {el.attrib["name"]: el.attrib["value"] for el in cmdline.findall(f"{Q}env")} if cmdline is not None else {}
    return root, args, envs


class SyntaxAndPackagingTests(unittest.TestCase):
    def test_all_shell_scripts_pass_bash_syntax_check(self):
        scripts = [
            "bin/omvm",
            "bin/omac",
            "share/qemu-v2.sh",
            "share/ingest-vmxfer.sh",
            "share/bake-golden.sh",
            "share/bake-xcode-dmg.sh",
            "share/guest-login.sh",
            "share/run-on-macos.sh",
            "share/stream-host.sh",
            "share/omvm-display-follow.sh",
            "share/70-desktop.sh",
            "share/71-reduce-effects.sh",
            "packaging/libvirt/50-omvm",
            "packaging/omvm-power-changed",
        ]
        for rel in scripts:
            path = ROOT / rel
            with self.subTest(script=rel):
                res = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, f"{rel}: {res.stderr}")

    def test_all_python_scripts_compile_cleanly(self):
        py_files = [ROOT / "bin" / "omvm-gui"]
        py_files.extend(sorted((ROOT / "share").glob("*.py")))
        py_files.extend(sorted((ROOT / "share" / "omac").glob("*.py")))
        py_files.extend(sorted((ROOT / "tests").glob("*.py")))
        with tempfile.TemporaryDirectory() as tmp:
            for path in py_files:
                with self.subTest(script=str(path.relative_to(ROOT))):
                    cfile = Path(tmp) / (path.name + ".pyc")
                    py_compile.compile(str(path), cfile=str(cfile), doraise=True)

    @staticmethod
    def bash_array(text, name):
        """The words of a top-level bash array NAME=( ... ) in a PKGBUILD:
        quotes, comments (which may hold parentheses) and newlines handled."""
        m = re.search(rf"^{name}=\(", text, re.M)
        if not m:
            return None
        i, words, cur, quote, have = m.end(), [], "", None, False
        while i < len(text):
            c = text[i]
            if quote:
                if c == quote:
                    quote = None
                else:
                    cur += c
            elif c in "'\"":
                quote, have = c, True
            elif c == "#" and not cur and not have:
                i = text.index("\n", i)
                continue
            elif c in " \t\n":
                if have:
                    words.append(cur)
                cur, have = "", False
            elif c == ")":
                if have:
                    words.append(cur)
                return words
            else:
                cur += c
                have = True
            i += 1
        raise AssertionError(f"unterminated {name}=(")

    def test_pkgbuild_dependencies_parse_whole_and_omit_sep_uid1_fairplay(self):
        pkgbuild = (ROOT / "packaging" / "aur" / "PKGBUILD").read_text()
        deps = self.bash_array(pkgbuild, "depends")
        opts = self.bash_array(pkgbuild, "optdepends")
        self.assertIsNotNone(deps)
        self.assertIsNotNone(opts)
        # The whole arrays, past the comments with parentheses in them.
        for dep in ("bash", "sudo", "jq", "gum", "libvirt", "qemu-img", "zstd", "exfatprogs", "libusb",
                    "vulkan-driver", "tigervnc", "wl-clipboard", "hyprland"):
            self.assertIn(dep, deps)
        opt_names = [o.split(":", 1)[0] for o in opts]
        for opt in ("virt-manager", "python-gobject", "sunshine", "qemu-vmapple", "mesa-honeykrisp-vmapple"):
            self.assertIn(opt, opt_names)
        self.assertTrue(all(":" in o for o in opts), opts)
        self.assertEqual(self.bash_array("x=(a # (b)\n 'c d' e)\n", "x"), ["a", "c d", "e"])
        for name in deps + opt_names:
            for forbidden in ("sep", "uid1", "fairplay", "apple-services", "apple-helpers"):
                self.assertNotIn(forbidden, name.lower(), f"PKGBUILD must not depend on {name}")
        for desc in opts:
            for forbidden in ("uid1", "fairplay", "apple-services", "apple-helpers"):
                self.assertNotIn(forbidden, desc.lower(), desc)

    def test_pkgbuild_installs_no_apple_helper_or_system_units(self):
        pkgbuild = (ROOT / "packaging" / "aur" / "PKGBUILD").read_text()
        body = pkgbuild[pkgbuild.index("package() {"):]
        code = "\n".join(l.split("#", 1)[0] for l in body.splitlines())
        for unit in ("omvm-uid1-provider.service", "omvm-sep-identity.service", "omvm-fairplay@.service"):
            self.assertNotIn(unit, code)
        # Nothing goes into a system unit directory, by name or by glob; the one
        # user unit is omvm-power.service.
        self.assertNotRegex(code, r"systemd/system\b")
        self.assertEqual(re.findall(r"systemd/user/[^\s\"']+", code), ["systemd/user/omvm-power.service"])
        self.assertNotRegex(code, r"\*\.service|\.service\*|systemd/user\"?\s*$")
        # share/ (which holds the opt-in Apple helper units) is copied whole, but
        # only to omvm's private share directory, where systemd never looks.
        copies = re.findall(r"^\s*cp\s.*$", code, re.M)
        self.assertTrue(any(re.search(r"\bshare\s+\"\$pkgdir/usr/lib/omvm/share\"", c) for c in copies), copies)
        for c in copies:
            self.assertNotIn("systemd", c)
        self.assertTrue((ROOT / "share" / "omvm-uid1-provider.service").exists())


class LibvirtDomainBasicTierTests(unittest.TestCase):
    def run_domain(self, vmdir: Path, env_extra=None, qemu="/usr/lib/qemu-vmapple/qemu-system-aarch64"):
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(vmdir.parent / "home"),
            "XDG_CONFIG_HOME": str(vmdir.parent / "config"),
            "XDG_RUNTIME_DIR": str(vmdir.parent / "run"),
            "VK_DRIVER_FILES": HEADLESS_ICD,
            "OMVM_RECORD_MAC": "1",   # as `omvm virt` runs it
        }
        self.scrub = vmdir.parent
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [
                "python3",
                str(ROOT / "share" / "libvirt-domain.py"),
                "macos",
                str(vmdir),
                qemu,
                str(vmdir.parent / "AVPBooter.vmapple2.test.bin"),
                "1234567890",
                "42541",
                "8",
                "16",
            ],
            env=env,
            capture_output=True,
            text=True,
        )

    def assert_basic_profile(self, xml_text: str, expect_vcap: bool):
        root, args, envs = parse_domain_xml(xml_text)
        self.assertEqual(root.attrib.get("type"), "kvm")
        os_type = root.find("os/type")
        self.assertIsNotNone(os_type)
        self.assertEqual(os_type.attrib.get("arch"), "aarch64")
        self.assertEqual(os_type.attrib.get("machine"), "vmapple")
        cpu = root.find("cpu")
        self.assertIsNotNone(cpu)
        self.assertEqual(cpu.attrib.get("mode"), "host-passthrough")
        self.assertIsNotNone(root.find("memoryBacking/source[@type='memfd']"))
        self.assertIsNotNone(root.find("memoryBacking/access[@mode='shared']"))
        tier_el = root.find(f"metadata/{O}omvm/{O}tier")
        self.assertIsNotNone(tier_el)
        self.assertEqual(tier_el.text, "basic")
        emu = root.findtext("devices/emulator")
        self.assertIn("qemu-vmapple", emu)

        # Machine args: strictly uuid + aux-ram-share=on (no identity=on, serial=, mlb=).
        m_idx = args.index("-machine")
        self.assertEqual(args[m_idx + 1], "uuid=1234567890,aux-ram-share=on")

        # Disks: vmapple-virtio-blk-pci aux + root, with apple-vendor-cap only for v2.
        blk_devs = [a for a in args if a.startswith("vmapple-virtio-blk-pci,")]
        self.assertEqual(len(blk_devs), 2)
        for dev in blk_devs:
            if expect_vcap:
                self.assertIn(",apple-vendor-cap=on", dev)
            else:
                self.assertNotIn("apple-vendor-cap", dev)

        # NAT networking, USB input, PipeWire audio.
        self.assertTrue(any(a.startswith("user,id=net0,ipv6=off,hostfwd=tcp:127.0.0.1:42541-:22") for a in args))
        self.assertTrue(any(a.startswith("virtio-net-pci,netdev=net0,mac=") for a in args))
        self.assertIn("qemu-xhci,id=omvm-usb", args)
        self.assertIn("usb-kbd,bus=omvm-usb.0", args)
        self.assertIn("usb-vmapple-tablet,bus=omvm-usb.0", args)
        self.assertIn("pipewire,id=snd0,out.stream-name=macos,in.stream-name=macos", args)
        self.assertTrue(any(a.startswith("virtio-sound-pci,audiodev=snd0,streams=2") for a in args))

        # reims-vgpu / Honeykrisp GPU environment.
        self.assertIn("asahi_icd.aarch64.json", envs["VK_DRIVER_FILES"])
        self.assertEqual(envs["REIMS_VGPU_WINDOW"], "0")
        self.assertEqual(envs["REIMS_VGPU_MAX_REFRESH_HZ"], "60")
        self.assertEqual(envs["REIMS_VGPU_LOG"], "error")
        self.assertTrue(envs["TMPDIR"].endswith("/.cache/reims-vgpu"))
        self.assertEqual(envs["XDG_RUNTIME_DIR"], str(self.scrub / "run"))

        # Zero SEP / UID1 / FairPlay / Apple-identity leakage anywhere in XML.
        assert_no_identity_tokens(self, xml_text, self.scrub)

    def test_legacy_v1_basic_tier_default_and_explicit(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            vmdir = base / "vm"
            vmdir.mkdir()
            (vmdir / "vm.json").write_text(make_vm_json(version=1))
            # Even if host has Apple-services provider staged, basic tier ignores it.
            write_fake_provider(base / "config" / "omvm" / "apple-services")
            for extra in ({}, {"OMVM_TIER": "basic", "OMVM_FAIRPLAY": "1"}):
                with self.subTest(extra=extra):
                    res = self.run_domain(vmdir, extra)
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assert_basic_profile(res.stdout, expect_vcap=False)

    def test_factory_v2_basic_tier_has_vendor_cap_and_zero_sep_uid1_identity(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            vmdir = base / "vm"
            vmdir.mkdir()
            (vmdir / "vm.json").write_text(make_vm_json(version=2))
            (vmdir / "apple_vendor_cap").touch()
            (vmdir / "serial").write_text("Z012345678\n")
            (vmdir / "mlb").write_text("C0200000000000001\n")
            write_fake_provider(base / "config" / "omvm" / "apple-services")
            for extra in ({}, {"OMVM_TIER": "basic", "OMVM_FAIRPLAY": "1"}):
                with self.subTest(extra=extra):
                    res = self.run_domain(vmdir, extra)
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assert_basic_profile(res.stdout, expect_vcap=True)

    def test_explicit_basic_tier_overrides_vmdir_apple_services_and_provider(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            vmdir = base / "vm"
            vmdir.mkdir()
            (vmdir / "vm.json").write_text(make_vm_json(version=2))
            (vmdir / "apple_vendor_cap").touch()
            (vmdir / "apple_services").touch()
            (vmdir / "serial").write_text("Z012345678\n")
            write_fake_provider(vmdir)
            res = self.run_domain(vmdir, {"OMVM_TIER": "basic", "OMVM_FAIRPLAY": "1"})
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assert_basic_profile(res.stdout, expect_vcap=True)

    def test_basic_tier_refuses_identity_qemu_and_invalid_tier(self):
        with tempfile.TemporaryDirectory() as td:
            vmdir = Path(td) / "vm"
            vmdir.mkdir()
            r1 = self.run_domain(vmdir, {"OMVM_TIER": "basic"},
                                 qemu="/usr/lib/omvm-apple-services/qemu-system-aarch64")
            self.assertNotEqual(r1.returncode, 0)
            self.assertIn("basic tier must not use identity QEMU", r1.stderr)
            r2 = self.run_domain(vmdir, {"OMVM_TIER": "bogus"})
            self.assertNotEqual(r2.returncode, 0)
            self.assertIn("invalid OMVM_TIER", r2.stderr)

    def test_apple_services_opt_in_remains_isolated(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            vmdir = base / "vm"
            vmdir.mkdir()
            (vmdir / "vm.json").write_text(make_vm_json(version=2))
            (vmdir / "apple_vendor_cap").touch()
            (vmdir / "serial").write_text("Z012345678\n")
            write_fake_provider(base / "config" / "omvm" / "apple-services")
            res = self.run_domain(
                vmdir,
                {"OMVM_TIER": "apple-services", "OMVM_FAIRPLAY": "1"},
                qemu="/usr/lib/omvm-apple-services/qemu-system-aarch64",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            root, args, envs = parse_domain_xml(res.stdout)
            self.assertEqual(root.findtext(f"metadata/{O}omvm/{O}tier"), "apple-services")
            m_idx = args.index("-machine")
            self.assertEqual(args[m_idx + 1], "uuid=1234567890,aux-ram-share=on,identity=on,serial=Z012345678")
            self.assertIn("apple-fairplay-pci,relay-socket=/run/omvm-fairplay-managed-macos/relay.sock", args)
            self.assertEqual(envs["OMVM_MAILBOX"], "1")
            self.assertEqual(envs["OMVM_IDENTITY_SIGNER"], "/run/omvm-identity/sep.sock")

    def test_libvirt_mode_round_trip_preserves_basic_tier_zero_sep(self):
        with tempfile.TemporaryDirectory() as td:
            vmdir = Path(td) / "vm"
            vmdir.mkdir()
            (vmdir / "apple_vendor_cap").touch()
            base_xml = self.run_domain(vmdir, {"OMVM_TIER": "basic"}).stdout
            _, _, base_env = parse_domain_xml(base_xml)
            self.assertEqual(base_env["VK_DRIVER_FILES"], HEADLESS_ICD)
            loc = subprocess.run(
                ["python3", str(ROOT / "share" / "libvirt-mode.py"), "local",
                 "3024x1964@254", "120", "wayland-1", str(Path(td) / "run"), WAYLAND_ICD],
                input=base_xml, capture_output=True, text=True, check=True,
            ).stdout
            _, _, loc_env = parse_domain_xml(loc)
            self.assertEqual(loc_env["VK_DRIVER_FILES"], WAYLAND_ICD)
            self.assertEqual(loc_env["OMVM_REMOTE_VK_DRIVER_FILES"], HEADLESS_ICD)
            rem = subprocess.run(
                ["python3", str(ROOT / "share" / "libvirt-mode.py"), "remote"],
                input=loc, capture_output=True, text=True, check=True,
            ).stdout
            # Back in remote mode: exactly the original remote ICD, not the
            # local one, and no saved copy left behind.
            _, _, rem_env = parse_domain_xml(rem)
            self.assertEqual(rem_env["VK_DRIVER_FILES"], HEADLESS_ICD)
            self.assertNotIn("OMVM_REMOTE_VK_DRIVER_FILES", rem_env)
            self.assertNotIn("WAYLAND_DISPLAY", rem_env)
            self.assert_basic_profile(rem, expect_vcap=True)

    def mac_of(self, res):
        self.assertEqual(res.returncode, 0, res.stderr)
        _, args, _ = parse_domain_xml(res.stdout)
        nic = [a for a in args if a.startswith("virtio-net-pci,netdev=net0,mac=")]
        cfg = [a for a in args if a.startswith("vmapple-cfg.mac-wifi0=")]
        self.assertEqual(len(nic), 1)
        self.assertEqual(len(cfg), 1)
        mac = nic[0].split("mac=", 1)[1].split(",", 1)[0]
        self.assertEqual(cfg[0], f"vmapple-cfg.mac-wifi0={mac}")
        return mac

    def vm_with_json_mac(self, base, name, mac):
        vmdir = base / name
        vmdir.mkdir()
        vmj = json.loads(make_vm_json(version=2))
        vmj["networks"] = [{"mac": mac, "type": "nat"}]
        (vmdir / "vm.json").write_text(json.dumps(vmj))
        return vmdir

    def test_mac_wifi0_derived_in_basic_tier_ignores_vm_json(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # Basic tier carries no identity values: neither vm.json's own MAC
            # nor its QEMU one; a2:<dom_uuid[:5]>, persisted.
            for name, json_mac in (("vm1", "52:54:00:76:61:71"), ("vm2", "D2:11:22:33:44:55")):
                with self.subTest(json_mac=json_mac):
                    vmdir = self.vm_with_json_mac(base, name, json_mac)
                    mac = self.mac_of(self.run_domain(vmdir, {"OMVM_TIER": "basic"}))
                    self.assertEqual(mac, "a2:c4:07:46:92:d5")
                    self.assertEqual((vmdir / "mac_wifi0").read_text(), "a2:c4:07:46:92:d5\n")
            # The domain UUID is per VM name, so a clone gets its own MAC.
            vm3 = self.vm_with_json_mac(base, "vm3", "D2:11:22:33:44:55")
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(base / "home"),
                   "XDG_RUNTIME_DIR": str(base / "run"), "OMVM_TIER": "basic"}
            r = subprocess.run(["python3", str(ROOT / "share" / "libvirt-domain.py"), "other", str(vm3),
                                "/usr/lib/qemu-vmapple/qemu-system-aarch64", str(base / "fw.bin"), "1", "2222", "4", "4"],
                               env=env, capture_output=True, text=True)
            other = self.mac_of(r)
            self.assertNotEqual(other, "a2:c4:07:46:92:d5")
            self.assertTrue(other.startswith("a2:"))

    def test_mac_wifi0_from_vm_json_only_in_apple_services_tier(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            vmdir = self.vm_with_json_mac(base, "vm1", "D2:11:22:33:44:55")
            res = self.run_domain(vmdir, {"OMVM_TIER": "apple-services", "OMVM_FAIRPLAY": "0"},
                                  qemu="/usr/lib/omvm-apple-services/qemu-system-aarch64")
            self.assertEqual(self.mac_of(res), "d2:11:22:33:44:55")
            self.assertEqual((vmdir / "mac_wifi0").read_text(), "d2:11:22:33:44:55\n")
            # A QEMU (52:54:00) MAC in vm.json is never adopted from there.
            vm2 = self.vm_with_json_mac(base, "vm2", "52:54:00:76:61:71")
            res = self.run_domain(vm2, {"OMVM_TIER": "apple-services", "OMVM_FAIRPLAY": "0"},
                                  qemu="/usr/lib/omvm-apple-services/qemu-system-aarch64")
            self.assertEqual(self.mac_of(res), "a2:c4:07:46:92:d5")

    def test_mac_wifi0_pin_is_used_as_written(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for pin in ("a2:aa:bb:cc:dd:ee", "52:54:00:12:34:56", "D2:11:22:33:44:55"):
                with self.subTest(pin=pin):
                    vmdir = self.vm_with_json_mac(base, "vm-" + pin.replace(":", ""), "D2:99:99:99:99:99")
                    (vmdir / "mac_wifi0").write_text(pin + "\n")
                    for tier in ("basic", "apple-services"):
                        q = ("/usr/lib/omvm-apple-services/qemu-system-aarch64" if tier == "apple-services"
                             else "/usr/lib/qemu-vmapple/qemu-system-aarch64")
                        res = self.run_domain(vmdir, {"OMVM_TIER": tier, "OMVM_FAIRPLAY": "0"}, qemu=q)
                        self.assertEqual(self.mac_of(res), pin.lower())
                    self.assertEqual((vmdir / "mac_wifi0").read_text(), pin + "\n")   # not rewritten

    def test_invalid_mac_wifi0_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for bad in ("01:00:5e:00:00:01", "ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00", "a2:aa:bb:cc:dd",
                        "zz:aa:bb:cc:dd:ee", "", "a2-aa-bb-cc-dd-ee"):
                with self.subTest(bad=bad):
                    vmdir = base / ("bad" + str(abs(hash(bad))))
                    vmdir.mkdir()
                    (vmdir / "mac_wifi0").write_text(bad + "\n")
                    res = self.run_domain(vmdir, {"OMVM_TIER": "basic"})
                    self.assertNotEqual(res.returncode, 0)
                    self.assertIn("is not a unicast MAC", res.stderr)
                    self.assertEqual(res.stdout, "")
                    self.assertEqual((vmdir / "mac_wifi0").read_text(), bad + "\n")

    def test_mac_wifi0_not_written_on_an_erroring_run(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cases = [
                # basic tier, a per-VM provider file without the opt-in
                ("provider", {}, lambda d: write_fake_provider(d)),
                # apple-services tier, a serial that would inject machine properties
                ("serial", {"OMVM_TIER": "apple-services"}, lambda d: (d / "serial").write_text("Z01,foo=on\n")),
                ("mlb", {"OMVM_TIER": "apple-services"}, lambda d: (d / "mlb").write_text("c02-lower\n")),
            ]
            for label, env, prep in cases:
                with self.subTest(label=label):
                    vmdir = self.vm_with_json_mac(base, label, "D2:11:22:33:44:55")
                    prep(vmdir)
                    q = ("/usr/lib/omvm-apple-services/qemu-system-aarch64" if env.get("OMVM_TIER") == "apple-services"
                         else "/usr/lib/qemu-vmapple/qemu-system-aarch64")
                    res = self.run_domain(vmdir, {"OMVM_FAIRPLAY": "0", **env}, qemu=q)
                    self.assertNotEqual(res.returncode, 0)
                    self.assertEqual(res.stdout, "")
                    self.assertFalse((vmdir / "mac_wifi0").exists())

    def test_tier_switches_and_contradictions(self):
        apple_q = "/usr/lib/omvm-apple-services/qemu-system-aarch64"
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            vmdir = base / "vm"
            vmdir.mkdir()
            (vmdir / "vm.json").write_text(make_vm_json(version=1))
            tier = lambda res: (self.assertEqual(res.returncode, 0, res.stderr),
                                ET.fromstring(res.stdout).findtext(f"metadata/{O}omvm/{O}tier"))[1]
            # OMVM_APPLE_SERVICES=1/0 without OMVM_TIER.
            self.assertEqual(tier(self.run_domain(vmdir, {"OMVM_APPLE_SERVICES": "1", "OMVM_FAIRPLAY": "0"},
                                                  qemu=apple_q)), "apple-services")
            self.assertEqual(tier(self.run_domain(vmdir, {"OMVM_APPLE_SERVICES": "0"})), "basic")
            # The VM's flag file opts in implicitly; OMVM_APPLE_SERVICES=0 or OMVM_TIER=basic wins.
            (vmdir / "apple_services").touch()
            self.assertEqual(tier(self.run_domain(vmdir, {"OMVM_FAIRPLAY": "0"}, qemu=apple_q)), "apple-services")
            self.assertEqual(tier(self.run_domain(vmdir, {"OMVM_APPLE_SERVICES": "0"})), "basic")
            self.assertEqual(tier(self.run_domain(vmdir, {"OMVM_TIER": "basic"})), "basic")
            (vmdir / "apple_services").unlink()
            self.assertEqual(tier(self.run_domain(vmdir, {})), "basic")
            # Agreeing combinations are fine, contradicting ones are errors.
            self.assertEqual(tier(self.run_domain(vmdir, {"OMVM_TIER": "apple-services", "OMVM_APPLE_SERVICES": "1",
                                                          "OMVM_FAIRPLAY": "0"}, qemu=apple_q)), "apple-services")
            self.assertEqual(tier(self.run_domain(vmdir, {"OMVM_TIER": "basic", "OMVM_APPLE_SERVICES": "0"})), "basic")
            for env in ({"OMVM_TIER": "basic", "OMVM_APPLE_SERVICES": "1"},
                        {"OMVM_TIER": "apple-services", "OMVM_APPLE_SERVICES": "0"}):
                with self.subTest(env=env):
                    r = self.run_domain(vmdir, env, qemu=apple_q)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn("contradicts", r.stderr)
            r = self.run_domain(vmdir, {"OMVM_APPLE_SERVICES": "yes"})
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("invalid OMVM_APPLE_SERVICES", r.stderr)

    def test_vmdir_identity_provider_needs_the_opt_in(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            vmdir = base / "vm"
            vmdir.mkdir()
            write_fake_provider(vmdir)
            r = self.run_domain(vmdir, {})
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("identity-provider.json needs the experimental Apple services", r.stderr)
            # An explicit basic choice ignores it; the opt-in uses it.
            self.assertEqual(self.run_domain(vmdir, {"OMVM_TIER": "basic"}).returncode, 0)
            self.assertEqual(self.run_domain(vmdir, {"OMVM_APPLE_SERVICES": "0"}).returncode, 0)
            r = self.run_domain(vmdir, {"OMVM_APPLE_SERVICES": "1", "OMVM_FAIRPLAY": "0"},
                                qemu="/usr/lib/omvm-apple-services/qemu-system-aarch64")
            self.assertEqual(r.returncode, 0, r.stderr)
            _, _, envs = parse_domain_xml(r.stdout)
            self.assertEqual(envs["OMVM_IDENTITY_SIGNER"], "/run/omvm-identity/sep.sock")
            self.assertEqual(envs["OMVM_IDENTITY_CERT_CHAIN"], str(vmdir / "chain.pem"))

    def test_basic_tier_refuses_omvm_apple_qemu_wherever_it_is(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            vmdir = base / "vm"
            vmdir.mkdir()
            real = base / "builds" / "identity-qemu" / "qemu-system-aarch64"
            real.parent.mkdir(parents=True)
            real.write_text("")
            link = base / "elsewhere" / "qemu-system-aarch64"
            link.parent.mkdir()
            link.symlink_to(real)
            for q in (real, link):
                with self.subTest(qemu=str(q)):
                    r = self.run_domain(vmdir, {"OMVM_TIER": "basic", "OMVM_APPLE_QEMU": str(real)}, qemu=str(q))
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn("basic tier must not use identity QEMU", r.stderr)
            # Some other QEMU is fine.
            other = base / "qemu-vmapple" / "qemu-system-aarch64"
            other.parent.mkdir()
            other.write_text("")
            r = self.run_domain(vmdir, {"OMVM_TIER": "basic", "OMVM_APPLE_QEMU": str(real)}, qemu=str(other))
            self.assertEqual(r.returncode, 0, r.stderr)


class FactoryV2WrapperAndSetupTests(unittest.TestCase):
    def test_qemu_v2_wrapper_basic_vs_apple_services(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            fake_qemu = tdp / "qemu-system-aarch64"
            write_executable(fake_qemu, "#!/usr/bin/env bash\nprintf '%s\\n' \"$@\"\n")
            sample_args = [
                "-machine", "vmapple,uuid=1234",
                "-device", "vmapple-virtio-blk-pci,variant=aux,drive=aux",
                "-device", "vmapple-virtio-blk-pci,variant=root,drive=root",
            ]
            # Basic tier: ONLY apple-vendor-cap=on, no identity=on or serial=.
            r_basic = subprocess.run(
                [str(ROOT / "share" / "qemu-v2.sh"), *sample_args],
                env={"PATH": os.environ["PATH"], "OMVM_V2_QEMU": str(fake_qemu), "OMVM_V2_IDENTITY": "0"},
                capture_output=True, text=True, check=True,
            )
            lines = r_basic.stdout.splitlines()
            self.assertEqual(lines[lines.index("-machine") + 1], "vmapple,uuid=1234")
            self.assertIn("vmapple-virtio-blk-pci,variant=aux,drive=aux,apple-vendor-cap=on", lines)
            self.assertIn("vmapple-virtio-blk-pci,variant=root,drive=root,apple-vendor-cap=on", lines)
            self.assertNotIn("identity=on", r_basic.stdout)
            self.assertNotIn("serial=", r_basic.stdout)

            # Apple-services tier: adds identity=on,serial=... AND apple-vendor-cap=on.
            r_apple = subprocess.run(
                [str(ROOT / "share" / "qemu-v2.sh"), *sample_args],
                env={
                    "PATH": os.environ["PATH"],
                    "OMVM_V2_QEMU": str(fake_qemu),
                    "OMVM_V2_IDENTITY": "1",
                    "OMVM_V2_SERIAL": "ZABCDEF123",
                },
                capture_output=True, text=True, check=True,
            )
            lines = r_apple.stdout.splitlines()
            self.assertEqual(lines[lines.index("-machine") + 1], "vmapple,uuid=1234,identity=on,serial=ZABCDEF123")
            self.assertIn("vmapple-virtio-blk-pci,variant=aux,drive=aux,apple-vendor-cap=on", lines)
            self.assertIn("vmapple-virtio-blk-pci,variant=root,drive=root,apple-vendor-cap=on", lines)

    def test_v2_setup_env_basic_tier_needs_no_apple_qemu_or_sep(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            img = base / "tahoe-26.4-25E246-restore"
            (img / "guest").mkdir(parents=True)
            (img / "guest" / "vm.json").write_text(make_vm_json(version=2))
            (img / "guest" / "serial").write_text("Z012345678\n")
            basic_qemu = base / "qemu-vmapple"
            write_executable(basic_qemu, hz.VENDOR_CAP_QEMU)
            write_fake_provider(base / "config" / "omvm" / "apple-services")

            # Run v2_setup_env inside a subshell sourcing functions from bin/omvm.
            omvm_lib = hz.omvm_lib(base)
            env = {
                "PATH": os.environ["PATH"],
                "HOME": str(base),
                "XDG_CONFIG_HOME": str(base / "config"),
                "OMVM_DATA": str(base / "data"),
                "OMVM_SHARE": str(ROOT / "share"),
                "OMVM_QEMU": str(basic_qemu),
                "OMVM_APPLE_QEMU": str(base / "missing-apple-qemu"),
                # Poison env with Apple-services vars to verify basic tier strips them.
                "OMVM_MAILBOX": "1",
                "OMVM_IDENTITY_SIGNER": "/run/omvm-identity/sep.sock",
            }
            probe = (
                f'source "{omvm_lib}"\n'
                f'v2_setup_env "{img}"\n'
                'printf "QEMU_BIN=%s\\nOMVM_V2_QEMU=%s\\nOMVM_V2_IDENTITY=%s\\n'
                'OMVM_V2_SERIAL=%s\\nOMVM_MAILBOX=%s\\nOMVM_IDENTITY_SIGNER=%s\\n" '
                '"${QEMU_BIN:-}" "${OMVM_V2_QEMU:-}" "${OMVM_V2_IDENTITY:-}" '
                '"${OMVM_V2_SERIAL:-}" "${OMVM_MAILBOX:-}" "${OMVM_IDENTITY_SIGNER:-}"\n'
            )
            res = subprocess.run(["bash", "-c", probe], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            kv = dict(line.split("=", 1) for line in res.stdout.splitlines() if "=" in line)
            self.assertEqual(kv["QEMU_BIN"], str(ROOT / "share" / "qemu-v2.sh"))
            self.assertEqual(kv["OMVM_V2_QEMU"], str(basic_qemu))
            self.assertEqual(kv["OMVM_V2_IDENTITY"], "0")
            self.assertEqual(kv["OMVM_V2_SERIAL"], "")
            self.assertEqual(kv["OMVM_MAILBOX"], "")
            self.assertEqual(kv["OMVM_IDENTITY_SIGNER"], "")

            # In apple-services tier without OMVM_APPLE_QEMU, fails with explicit message.
            # (on the one verified board: elsewhere the J314c gate stops it first)
            dt = base / "dt-compatible"
            dt.write_bytes(hz.J314C)
            probe_apple = (f'source "{omvm_lib}"\n'
                           f'v2_setup_env "{img}" apple-services\n')
            res_apple = subprocess.run(["bash", "-c", probe_apple], env={**env, "OMVM_TEST_DT_COMPAT": str(dt)},
                                       capture_output=True, text=True)
            self.assertNotEqual(res_apple.returncode, 0)
            self.assertIn("apple-services tier", res_apple.stderr)
            self.assertIn("missing-apple-qemu", res_apple.stderr)

    def virt_bundle(self, base: Path, vm_json: str, *args, **env):
        """`omvm virt` of a new VM, hermetic: temporary XDG_RUNTIME_DIR, a
        hyprctl that fails, explicit remote mode, stub virsh/systemctl/git."""
        h = hz.OmvmEnv(base, vm_json=vm_json, bundle_serial="Z012345678")
        res = h.run("virt", "basicvm", hz.BUNDLE, "--mode", "remote", *args, **env)
        return h, res

    def test_cmd_virt_end_to_end_basic_tier_factory_v2_zero_sep_uid1(self):
        with tempfile.TemporaryDirectory() as td:
            h, res = self.virt_bundle(Path(td), make_vm_json(version=2))
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            vmdir = h.vmdir("basicvm")
            self.assertIn("v2 hardware model, apple-vendor-cap on", res.stdout)
            self.assertTrue((vmdir / "apple_vendor_cap").exists())
            self.assertFalse((vmdir / "apple_services").exists())
            # The staged native serial is kept on disk but never emitted in basic tier.
            self.assertEqual((vmdir / "serial").read_text(), "Z012345678\n")
            # omvm-uid1-provider must never be touched by basic-tier virt.
            self.assertNotIn("omvm-uid1-provider", h.calls())
            xml_text = h.domain_xml("basicvm")
            self.assertEqual(xml_text, (vmdir / "domain.xml").read_text())
            self.assertIn("<tier>basic</tier>", xml_text)
            _, args, envs = parse_domain_xml(xml_text)
            blk = [a for a in args if a.startswith("vmapple-virtio-blk-pci,")]
            self.assertEqual(len(blk), 2)
            self.assertTrue(all(a.endswith(",apple-vendor-cap=on") for a in blk), blk)
            self.assertEqual(ET.fromstring(xml_text).findtext("devices/emulator"), str(h.qemu))
            self.assertEqual(envs["XDG_RUNTIME_DIR"], str(h.runtime))
            assert_no_identity_tokens(self, xml_text, h.base, what="Defined basic-tier XML")

    def test_cmd_virt_decides_v1_vs_v2_from_vm_json(self):
        # Real vm.json fixtures (base64 plists: hardwareModel's
        # DataRepresentationVersion, machineId's ECID) through cmd_virt's own
        # decision; the v1 bundle even carries a staged serial file.
        with tempfile.TemporaryDirectory() as td:
            h, res = self.virt_bundle(Path(td), make_vm_json(version=1))
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertFalse((h.vmdir("basicvm") / "apple_vendor_cap").exists())
            self.assertNotIn("apple-vendor-cap", h.domain_xml("basicvm"))
            self.assertNotIn("v2 hardware model", res.stdout)
        with tempfile.TemporaryDirectory() as td:
            h, res = self.virt_bundle(Path(td), make_vm_json(version=2, ecid=0x0123456789ABCDEF))
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertTrue((h.vmdir("basicvm") / "apple_vendor_cap").exists())
            self.assertEqual(h.domain_xml("basicvm").count("apple-vendor-cap=on"), 2)

    def test_cmd_virt_unreadable_vm_json_stops_and_removes_the_clone(self):
        for label, vm_json in (("garbage", "{not json"),
                               ("no model", json.dumps({"machineId": "AAAA"})),
                               ("bad base64", json.dumps({"hardwareModel": "!!!", "machineId": "!!!"}))):
            with self.subTest(vm_json=label), tempfile.TemporaryDirectory() as td:
                h, res = self.virt_bundle(Path(td), vm_json)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("cannot read its hardware model", res.stderr)
                self.assertNotIn("Traceback", res.stderr)
                self.assertFalse(h.vmdir("basicvm").exists())
                self.assertFalse(h.domain_path("basicvm").exists())


class FreshInstallPR3Tests(unittest.TestCase):
    def fresh_env(self, base: Path):
        return {
            "PATH": "/usr/bin:/bin",
            "HOME": str(base / "empty-home"),
            "XDG_CONFIG_HOME": str(base / "empty-config"),
            "XDG_DATA_HOME": str(base / "empty-data"),
            "OMVM_DATA": str(base / "empty-omvm-data"),
            "OMVM_IMAGES": str(base / "empty-images"),
            "OMVM_UNSUPPORTED_HW": "1",
        }

    def test_fresh_install_commands_do_not_silently_exit_under_pipefail(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            env = self.fresh_env(base)

            r_ver = subprocess.run(["bash", str(ROOT / "bin" / "omvm"), "version"],
                                   env=env, capture_output=True, text=True)
            self.assertEqual(r_ver.returncode, 0, r_ver.stderr)
            self.assertIn("omvm ", r_ver.stdout)

            r_doc = subprocess.run(["bash", str(ROOT / "bin" / "omvm"), "doctor"],
                                   env=env, capture_output=True, text=True)
            # Doctor runs every check and prints output: 0 on a healthy host, 1
            # for missing host pieces, never a silent exit 2.
            self.assertIn(r_doc.returncode, (0, 1), r_doc.stdout + r_doc.stderr)
            self.assertIn("host check", r_doc.stdout)
            self.assertIn("profile tier: basic", r_doc.stdout)
            self.assertIn("no guest image yet", r_doc.stdout)
            doc_out = r_doc.stdout + r_doc.stderr
            self.assertTrue(
                "running macOS-guest KVM kernel (" in doc_out
                or ("macOS-guest KVM patches missing from the running kernel (" in doc_out
                    and "boot a linux-aurora built from sapoepsilon/linux-aurora branch vmapple/kvm-macos-guest" in doc_out
                    and 'see README "Kernel"' in doc_out
                    and "pacman -Syu" not in doc_out),
                doc_out,
            )
            # The exit status says whether any check failed (✗), nothing else.
            self.assertEqual(r_doc.returncode, 1 if "✗" in r_doc.stdout else 0, doc_out)
            # The side kernel is named only in the missing-patches advice.
            if "linux-aurora-" + "vmapple" in doc_out:
                self.assertIn("keep linux-aurora-vmapple installed until then", doc_out)
            self.assertNotIn("omvm " + "kernel", doc_out)

            r_kern = subprocess.run(["bash", str(ROOT / "bin" / "omvm"), "kernel"],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(r_kern.returncode, 1, r_kern.stdout + r_kern.stderr)
            self.assertIn("unknown command 'kernel'", r_kern.stderr)

            r_imgs = subprocess.run(["bash", str(ROOT / "bin" / "omvm"), "images"],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(r_imgs.returncode, 0, r_imgs.stdout + r_imgs.stderr)


if __name__ == "__main__":
    unittest.main()
