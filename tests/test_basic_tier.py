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
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
QEMU_NS = "http://libvirt.org/schemas/domain/qemu/1.0"
OMVM_NS = "urn:omvm:domain:1"
Q = f"{{{QEMU_NS}}}"
O = f"{{{OMVM_NS}}}"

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

    def test_pkgbuild_omits_sep_uid1_fairplay_and_apple_helper_units(self):
        pkgbuild = (ROOT / "packaging" / "aur" / "PKGBUILD").read_text()
        dep_match = re.search(r"depends=\((.*?)\)", pkgbuild, re.S)
        opt_match = re.search(r"optdepends=\((.*?)\)", pkgbuild, re.S)
        self.assertIsNotNone(dep_match)
        self.assertIsNotNone(opt_match)
        deps_text = (dep_match.group(1) + "\n" + opt_match.group(1)).lower()
        for forbidden in ("sep", "uid1", "fairplay", "apple-services", "apple-helpers"):
            self.assertNotIn(forbidden, deps_text, f"PKGBUILD depends/optdepends must not require {forbidden}")
        # PKGBUILD must never install Apple-helper systemd units into /usr/lib/systemd/system.
        for unit in ("omvm-uid1-provider.service", "omvm-sep-identity.service", "omvm-fairplay@.service"):
            self.assertNotIn(unit, pkgbuild)


class LibvirtDomainBasicTierTests(unittest.TestCase):
    def run_domain(self, vmdir: Path, env_extra=None, qemu="/usr/lib/qemu-vmapple/qemu-system-aarch64"):
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(vmdir.parent / "home"),
            "XDG_CONFIG_HOME": str(vmdir.parent / "config"),
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "VK_DRIVER_FILES": "/usr/lib/mesa-honeykrisp-vmapple/headless/share/vulkan/icd.d/asahi_icd.aarch64.json",
        }
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [
                "python3",
                str(ROOT / "share" / "libvirt-domain.py"),
                "macos",
                str(vmdir),
                qemu,
                "/tmp/AVPBooter.vmapple2.test.bin",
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
        self.assertEqual(envs["XDG_RUNTIME_DIR"], "/run/user/1000")

        # Zero SEP / UID1 / FairPlay / Apple-identity leakage anywhere in XML.
        lower = xml_text.lower()
        for token in FORBIDDEN_BASIC_XML_TOKENS:
            self.assertNotIn(token, lower, f"Basic-tier XML must not contain {token!r}")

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
            loc = subprocess.run(
                ["python3", str(ROOT / "share" / "libvirt-mode.py"), "local",
                 "3024x1964@254", "120", "wayland-1", "/run/user/1000",
                 "/usr/lib/mesa-honeykrisp-vmapple/wayland/share/vulkan/icd.d/asahi_icd.aarch64.json"],
                input=base_xml, capture_output=True, text=True, check=True,
            ).stdout
            rem = subprocess.run(
                ["python3", str(ROOT / "share" / "libvirt-mode.py"), "remote"],
                input=loc, capture_output=True, text=True, check=True,
            ).stdout
            self.assert_basic_profile(rem, expect_vcap=True)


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
            write_executable(basic_qemu, "#!/usr/bin/env bash\nexit 0\n")
            write_fake_provider(base / "config" / "omvm" / "apple-services")

            # Run v2_setup_env inside a subshell sourcing functions from bin/omvm.
            omvm_lib = base / "omvm_lib.sh"
            src = (ROOT / "bin" / "omvm").read_text()
            omvm_lib.write_text(src.split('\ncase "${1:-help}" in\n')[0] + "\n")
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
            probe_apple = f'source "{omvm_lib}"\nv2_setup_env "{img}" apple-services\n'
            res_apple = subprocess.run(["bash", "-c", probe_apple], env=env, capture_output=True, text=True)
            self.assertNotEqual(res_apple.returncode, 0)
            self.assertIn("apple-services tier", res_apple.stderr)
            self.assertIn("missing-apple-qemu", res_apple.stderr)

    def test_cmd_virt_end_to_end_basic_tier_factory_v2_zero_sep_uid1(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            stub_bin = base / "bin"
            stub_bin.mkdir()
            data = base / "data"
            upstream = data / "upstream"
            images = data / "images"
            bundle = images / "tahoe-26.4-25E246-v1"
            (bundle / "guest").mkdir(parents=True)
            (bundle / "guest" / "disk.img").write_bytes(b"disk")
            (bundle / "guest" / "aux.img.trimmed").write_bytes(b"aux")
            (bundle / "guest" / "vm.json").write_text(make_vm_json(version=2))
            (bundle / "guest" / "serial").write_text("Z012345678\n")
            (upstream / ".git").mkdir(parents=True)
            (upstream / "artifacts" / "firmware").mkdir(parents=True)
            (upstream / "artifacts" / "firmware" / "AVPBooter.vmapple2.26.4.bin").write_bytes(b"boot")
            (upstream / "scripts").mkdir(parents=True)
            write_executable(upstream / "scripts" / "extract-ecid.py", "#!/usr/bin/env python3\nprint('1234567890')\n")
            basic_qemu = base / "qemu-vmapple" / "qemu-system-aarch64"
            basic_qemu.parent.mkdir(parents=True)
            write_executable(basic_qemu, "#!/usr/bin/env bash\nexit 0\n")
            defined_xml = base / "defined.xml"
            systemctl_log = base / "systemctl.log"
            write_executable(stub_bin / "git", "#!/usr/bin/env bash\nexit 0\n")
            write_executable(stub_bin / "gsettings", "#!/usr/bin/env bash\nexit 1\n")
            write_executable(
                stub_bin / "cp",
                "#!/usr/bin/env bash\nargs=()\nfor a in \"$@\"; do [ \"$a\" = --reflink=auto ] && continue; args+=(\"$a\"); done\nexec /bin/cp \"${args[@]}\"\n",
            )
            write_executable(stub_bin / "systemctl", f'#!/usr/bin/env bash\necho "$*" >> "{systemctl_log}"\nexit 0\n')
            write_executable(
                stub_bin / "virsh",
                textwrap.dedent(f"""\
                    #!/usr/bin/env bash
                    while [ $# -gt 0 ]; do
                        case "$1" in
                        -q) shift ;;
                        -c) shift 2 ;;
                        *) break ;;
                        esac
                    done
                    case "${{1:-}}" in
                    define) cp "$2" "{defined_xml}" ;;
                    dumpxml|dominfo) exit 1 ;;
                    *) exit 0 ;;
                    esac
                """),
            )
            env = {
                "PATH": f"{stub_bin}:/usr/bin:/bin",
                "HOME": str(base),
                "XDG_CONFIG_HOME": str(base / "config"),
                "OMVM_DATA": str(data),
                "OMVM_UPSTREAM": str(upstream),
                "OMVM_IMAGES": str(images),
                "OMVM_GUEST_USER": "testuser",
                "OMVM_QEMU": str(basic_qemu),
                "OMVM_APPLE_QEMU": str(base / "nonexistent-apple-qemu"),
                "OMVM_UNSUPPORTED_HW": "1",
            }
            res = subprocess.run(
                ["bash", str(ROOT / "bin" / "omvm"), "virt", "basicvm", "tahoe-26.4-25E246-v1"],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertTrue((images / "vms" / "basicvm" / "apple_vendor_cap").exists())
            self.assertFalse((images / "vms" / "basicvm" / "apple_services").exists())
            # omvm-uid1-provider must never be touched by basic-tier virt.
            if systemctl_log.exists():
                self.assertNotIn("omvm-uid1-provider", systemctl_log.read_text())
            xml_text = defined_xml.read_text()
            self.assertIn("<tier>basic</tier>", xml_text)
            self.assertIn("apple-vendor-cap=on", xml_text)
            self.assertIn("qemu-vmapple", xml_text)
            lower = xml_text.lower()
            for token in FORBIDDEN_BASIC_XML_TOKENS:
                self.assertNotIn(token, lower, f"Defined basic-tier XML must not contain {token!r}")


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
            # Doctor runs every check and prints output (exits 1 for missing host pieces, never silent exit 2).
            self.assertEqual(r_doc.returncode, 1, r_doc.stdout + r_doc.stderr)
            self.assertIn("host check", r_doc.stdout)
            self.assertIn("profile tier: basic", r_doc.stdout)
            self.assertIn("no guest image yet", r_doc.stdout)

            r_kern = subprocess.run(["bash", str(ROOT / "bin" / "omvm"), "kernel", "install"],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(r_kern.returncode, 1, r_kern.stdout + r_kern.stderr)
            self.assertIn("build it first: omvm kernel build", r_kern.stderr)

            r_imgs = subprocess.run(["bash", str(ROOT / "bin" / "omvm"), "images"],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(r_imgs.returncode, 0, r_imgs.stdout + r_imgs.stderr)


if __name__ == "__main__":
    unittest.main()
