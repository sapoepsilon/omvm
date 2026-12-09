#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The NIC MAC pin (share/libvirt-domain.py, VMDIR/mac_wifi0 + mac_wifi0.source).

- An auto-chosen MAC (source derived / vm.json) is worked out again on every
  definition, so a tier switch follows the rules in both directions: basic
  never takes vm.json's MAC, apple-services does.
- An owner's pin (source user, or a mac_wifi0 with no .source file, as written
  before the .source file existed) and a kept legacy MAC are used as written in
  either tier.
- `omvm virt` keeps the MAC an existing definition has when the VM has no
  mac_wifi0 yet (OMVM_KEEP_MAC), and puts the pin back if `virsh define` fails.
- An automatic record (.source derived / vm.json) keeps the MAC its rule
  gave on a second line: when the rule's input changes (vm.json's MAC, the
  VM's name) the record follows the rule again; a mac_wifi0 that differs from
  the recorded one was edited by hand and becomes the owner's pin.
- The generator writes the record only when asked (OMVM_RECORD_MAC=1, which
  `omvm virt` sets, not for --check); any other caller only gets the XML.
- -global vmapple-cfg.mac-wifi0 (guest-visible) is set for a new VM, and never
  added to an existing VM whose definition did not have it
  (OMVM_CFG_MAC_WIFI0=0) in either tier; only an explicit switch from basic to
  apple-services adds it.
- A mac_wifi0 that differs from the MAC recorded in its automatic .source is
  the owner's pin even when it equals the other rule's MAC.
- SSH_PORT must be 1-65535.
"""
import base64
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import omvm_harness as hz  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BASIC_Q = "/usr/lib/qemu-vmapple/qemu-system-aarch64"
APPLE_Q = "/usr/lib/omvm-apple-services/qemu-system-aarch64"
DERIVED = "a2:c4:07:46:92:d5"   # a2:<first 5 bytes of uuid5(URL, "omvm:macos")>
JSON_MAC = "d2:11:22:33:44:55"


def vm_json(mac):
    hw = base64.b64encode(plistlib.dumps({"DataRepresentationVersion": 2})).decode()
    mid = base64.b64encode(plistlib.dumps({"ECID": 0x1122334455667788})).decode()
    return json.dumps({"hardwareModel": hw, "machineId": mid, "networks": [{"mac": mac, "type": "nat"}]})


class GeneratorMacTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name)
        self.vmdir = self.base / "macos"
        self.vmdir.mkdir()
        (self.vmdir / "vm.json").write_text(vm_json(JSON_MAC.upper()))

    def run_domain(self, tier, *, port="42541", **env_extra):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.base / "home"),
               "XDG_CONFIG_HOME": str(self.base / "config"), "XDG_RUNTIME_DIR": str(self.base / "run"),
               "OMVM_TIER": tier, "OMVM_FAIRPLAY": "0", "OMVM_RECORD_MAC": "1", **env_extra}
        env = {k: v for k, v in env.items() if v is not None}
        q = APPLE_Q if tier == "apple-services" else BASIC_Q
        return subprocess.run([sys.executable, str(ROOT / "share" / "libvirt-domain.py"), "macos", str(self.vmdir), q,
                               str(self.base / "fw.bin"), "1234567890", port, "4", "4"],
                              env=env, capture_output=True, text=True)

    def mac(self, tier, **env_extra):
        r = self.run_domain(tier, **env_extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        nic = re.findall(r"virtio-net-pci,netdev=net0,mac=([0-9a-f:]+)", r.stdout)
        cfg = re.findall(r"vmapple-cfg\.mac-wifi0=([0-9a-f:]+)", r.stdout)
        self.assertEqual(len(nic), 1)
        self.assertEqual(nic, cfg)
        return nic[0]

    def pin(self):
        """(mac_wifi0, the source on .source's first line)."""
        src = self.vmdir / "mac_wifi0.source"
        return ((self.vmdir / "mac_wifi0").read_text().strip(),
                src.read_text().split("\n")[0].strip() if src.exists() else None)

    def test_basic_then_apple_services_takes_the_vm_json_mac(self):
        self.assertEqual(self.mac("basic"), DERIVED)
        self.assertEqual(self.pin(), (DERIVED, "derived"))
        self.assertEqual(self.mac("apple-services"), JSON_MAC)
        self.assertEqual(self.pin(), (JSON_MAC, "vm.json"))

    def test_apple_services_then_basic_never_keeps_the_vm_json_mac(self):
        self.assertEqual(self.mac("apple-services"), JSON_MAC)
        self.assertEqual(self.pin(), (JSON_MAC, "vm.json"))
        self.assertEqual(self.mac("basic"), DERIVED)
        self.assertEqual(self.pin(), (DERIVED, "derived"))
        self.assertEqual(self.mac("apple-services"), JSON_MAC)

    def test_owner_pin_wins_in_both_tiers(self):
        for source in (None, "user"):
            with self.subTest(source=source):
                (self.vmdir / "mac_wifi0").write_text("52:54:00:12:34:56\n")
                s = self.vmdir / "mac_wifi0.source"
                if source:
                    s.write_text(source + "\n")
                elif s.exists():
                    s.unlink()
                for tier in ("basic", "apple-services", "basic"):
                    self.assertEqual(self.mac(tier), "52:54:00:12:34:56")
                self.assertEqual(self.pin(), ("52:54:00:12:34:56", source))   # not rewritten

    def test_hand_edited_mac_with_a_stale_automatic_source_is_a_pin(self):
        # The owner writes their own MAC over a recorded derived / vm.json one
        # and leaves .source alone: it must win, not be overwritten.
        for first_tier, source in (("basic", "derived"), ("apple-services", "vm.json")):
            with self.subTest(source=source):
                for f in ("mac_wifi0", "mac_wifi0.source"):
                    (self.vmdir / f).unlink(missing_ok=True)
                self.mac(first_tier)
                self.assertEqual(self.pin()[1], source)
                (self.vmdir / "mac_wifi0").write_text("A2:11:22:33:44:55\n")
                r = self.run_domain("basic")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("keeping it as the owner's pin", r.stderr)
                self.assertEqual(self.pin(), ("a2:11:22:33:44:55", "user"))
                for tier in ("basic", "apple-services", "basic"):
                    self.assertEqual(self.mac(tier), "a2:11:22:33:44:55")
                self.assertEqual(self.pin(), ("a2:11:22:33:44:55", "user"))

    def test_hand_edited_invalid_mac_is_refused(self):
        self.mac("basic")
        (self.vmdir / "mac_wifi0").write_text("01:00:5e:00:00:01\n")   # multicast
        r = self.run_domain("basic")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not a unicast MAC", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_source_is_written_before_the_mac(self):
        # A mac_wifi0 that cannot be written: the run fails, prints no domain,
        # and leaves no .source or mac_wifi0 behind that would later read as a
        # pin (a mac_wifi0 without .source is the owner's).
        (self.vmdir / "mac_wifi0").mkdir()
        r = self.run_domain("basic")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("cannot record the network MAC", r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertFalse((self.vmdir / "mac_wifi0.source").exists())
        self.assertEqual(sorted(p.name for p in self.vmdir.iterdir()), ["mac_wifi0", "vm.json"])
        # An existing record is put back as it was.
        (self.vmdir / "mac_wifi0").rmdir()
        self.mac("basic")
        self.assertEqual(self.pin(), (DERIVED, "derived"))
        (self.vmdir / "mac_wifi0").unlink()
        (self.vmdir / "mac_wifi0").mkdir()
        r = self.run_domain("apple-services")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual((self.vmdir / "mac_wifi0.source").read_text(), f"derived\n{DERIVED}\n")

    def test_automatic_source_records_its_mac(self):
        self.mac("basic")
        self.assertEqual((self.vmdir / "mac_wifi0.source").read_text(), f"derived\n{DERIVED}\n")
        self.mac("apple-services")
        self.assertEqual((self.vmdir / "mac_wifi0.source").read_text(), f"vm.json\n{JSON_MAC}\n")

    def test_changed_vm_json_mac_is_followed_not_pinned(self):
        # Recorded from vm.json, untouched since: vm.json's MAC changes (the
        # VM was restored again). The record follows it instead of silently
        # becoming a permanent owner's pin.
        self.assertEqual(self.mac("apple-services"), JSON_MAC)
        new = "d2:aa:bb:cc:dd:ee"
        (self.vmdir / "vm.json").write_text(vm_json(new))
        r = self.run_domain("apple-services")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("which has changed since: following the rules again", r.stderr)
        self.assertEqual(self.pin(), (new, "vm.json"))
        self.assertEqual(self.mac("apple-services"), new)
        # The same for a derived MAC whose VM got another name: here, a record
        # of some other VM's derived MAC.
        for f in ("mac_wifi0", "mac_wifi0.source"):
            (self.vmdir / f).unlink()
        other = "a2:01:02:03:04:05"
        (self.vmdir / "mac_wifi0").write_text(other + "\n")
        (self.vmdir / "mac_wifi0.source").write_text(f"derived\n{other}\n")
        self.assertEqual(self.mac("basic"), DERIVED)
        self.assertEqual(self.pin(), (DERIVED, "derived"))

    def test_edit_of_a_recorded_mac_is_still_the_owners_pin(self):
        # The record says what the rule gave; a mac_wifi0 that differs from it
        # was edited by hand: it wins, even after vm.json changed too.
        self.mac("apple-services")
        (self.vmdir / "vm.json").write_text(vm_json("d2:aa:bb:cc:dd:ee"))
        (self.vmdir / "mac_wifi0").write_text("a2:11:22:33:44:55\n")
        r = self.run_domain("apple-services")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("keeping it as the owner's pin", r.stderr)
        self.assertEqual(self.pin(), ("a2:11:22:33:44:55", "user"))

    def test_bad_recorded_value_is_refused(self):
        (self.vmdir / "mac_wifi0").write_text(DERIVED + "\n")
        for text in (f"user\n{DERIVED}\n", f"derived\n{DERIVED}\nextra\n"):
            with self.subTest(source=text):
                (self.vmdir / "mac_wifi0.source").write_text(text)
                r = self.run_domain("basic")
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("mac_wifi0.source must be one of", r.stderr)

    def test_nothing_is_written_unless_asked(self):
        # Without OMVM_RECORD_MAC=1 (any caller but `omvm virt`) the generator
        # only prints: VMDIR is left as it was, also a read-only one.
        before = sorted(p.name for p in self.vmdir.iterdir())
        r = self.run_domain("basic", OMVM_RECORD_MAC=None)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"mac={DERIVED}", r.stdout)
        self.assertEqual(sorted(p.name for p in self.vmdir.iterdir()), before)
        if os.geteuid() != 0:
            self.vmdir.chmod(0o555)
            try:
                r = self.run_domain("apple-services", OMVM_RECORD_MAC=None)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn(f"mac={JSON_MAC}", r.stdout)
                r = self.run_domain("apple-services")
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("cannot record the network MAC", r.stderr)
            finally:
                self.vmdir.chmod(0o755)

    def test_cfg_mac_wifi0_only_when_wanted(self):
        # OMVM_CFG_MAC_WIFI0=0 (omvm virt, for a VM whose definition never had
        # it) leaves the guest-visible Wi-Fi MAC at QEMU's default in both
        # tiers: an already registered apple-services guest keeps its MAC too.
        r = self.run_domain("basic", OMVM_CFG_MAC_WIFI0="0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("vmapple-cfg.mac-wifi0", r.stdout)
        self.assertIn(f"mac={DERIVED}", r.stdout)
        r = self.run_domain("apple-services", OMVM_CFG_MAC_WIFI0="0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("vmapple-cfg.mac-wifi0", r.stdout)
        self.assertIn(f"mac={JSON_MAC}", r.stdout)
        self.assertEqual(self.mac("apple-services"), JSON_MAC)
        self.assertEqual(self.mac("basic"), DERIVED)

    def test_pin_equal_to_the_other_rules_mac_is_kept(self):
        # Copying the VM's own vm.json MAC into a derived record (or the
        # derived MAC into a vm.json one) is the likeliest pin anyone writes:
        # it differs from the recorded MAC, so it is the owner's, in any tier.
        for first_tier, source, pinned in (("basic", "derived", JSON_MAC), ("apple-services", "vm.json", DERIVED)):
            with self.subTest(source=source):
                for f in ("mac_wifi0", "mac_wifi0.source"):
                    (self.vmdir / f).unlink(missing_ok=True)
                self.mac(first_tier)
                self.assertEqual(self.pin()[1], source)
                (self.vmdir / "mac_wifi0").write_text(pinned + "\n")
                r = self.run_domain(first_tier)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("keeping it as the owner's pin", r.stderr)
                self.assertIn(f"mac={pinned}", r.stdout)
                self.assertEqual(self.pin(), (pinned, "user"))
                for tier in ("basic", "apple-services"):
                    self.assertEqual(self.mac(tier), pinned)

    def test_unknown_source_is_refused(self):
        (self.vmdir / "mac_wifi0").write_text(DERIVED + "\n")
        (self.vmdir / "mac_wifi0.source").write_text("guess\n")
        r = self.run_domain("basic")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("mac_wifi0.source must be one of", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_keep_mac_of_an_existing_definition(self):
        # A QEMU-era MAC is kept and pinned (legacy), in either tier after that.
        self.assertEqual(self.mac("basic", OMVM_KEEP_MAC="52:54:00:AB:CD:EF"), "52:54:00:ab:cd:ef")
        self.assertEqual(self.pin(), ("52:54:00:ab:cd:ef", "legacy"))
        self.assertEqual(self.mac("apple-services"), "52:54:00:ab:cd:ef")
        self.assertEqual(self.mac("basic"), "52:54:00:ab:cd:ef")

    def test_keep_mac_that_a_rule_gives_stays_automatic(self):
        self.assertEqual(self.mac("basic", OMVM_KEEP_MAC=DERIVED), DERIVED)
        self.assertEqual(self.pin(), (DERIVED, "derived"))
        (self.vmdir / "mac_wifi0").unlink()
        (self.vmdir / "mac_wifi0.source").unlink()
        self.assertEqual(self.mac("apple-services", OMVM_KEEP_MAC=JSON_MAC), JSON_MAC)
        self.assertEqual(self.pin(), (JSON_MAC, "vm.json"))
        self.assertEqual(self.mac("basic"), DERIVED)
        # A basic definition that somehow has vm.json's MAC keeps it as a pin:
        # basic never adopts it from vm.json, but never renumbers en0 either.
        (self.vmdir / "mac_wifi0").unlink()
        (self.vmdir / "mac_wifi0.source").unlink()
        self.assertEqual(self.mac("basic", OMVM_KEEP_MAC=JSON_MAC), JSON_MAC)
        self.assertEqual(self.pin(), (JSON_MAC, "legacy"))

    def test_keep_mac_the_tier_does_not_give_is_kept_as_legacy(self):
        # The apple-services tier gives vm.json's MAC; a kept MAC equal to the
        # derived one is not its rule's, so it is pinned and stays put.
        self.assertEqual(self.mac("apple-services", OMVM_KEEP_MAC=DERIVED), DERIVED)
        self.assertEqual(self.pin(), (DERIVED, "legacy"))
        self.assertEqual(self.mac("apple-services"), DERIVED)
        self.assertEqual(self.mac("apple-services"), DERIVED)

    def test_keep_mac_never_beats_an_existing_pin(self):
        (self.vmdir / "mac_wifi0").write_text("a2:aa:bb:cc:dd:ee\n")
        self.assertEqual(self.mac("basic", OMVM_KEEP_MAC="52:54:00:ab:cd:ef"), "a2:aa:bb:cc:dd:ee")

    def test_ssh_port_range(self):
        for port in ("65536", "99999"):
            with self.subTest(port=port):
                r = self.run_domain("basic", port=port)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("SSH_PORT must be 1-65535", r.stderr)
                self.assertFalse((self.vmdir / "mac_wifi0").exists())
        for port in ("1", "65535"):
            with self.subTest(port=port):
                self.assertEqual(self.run_domain("basic", port=port).returncode, 0)


class GeneratorIdentityChecksTests(unittest.TestCase):
    """share/libvirt-domain.py's other identity checks: which QEMU counts as
    the identity-enabled one, and the serial's length (20, as omvm's
    valid_serial and share/qemu-v2.sh)."""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name)
        self.vmdir = self.base / "macos"
        self.vmdir.mkdir()

    def run_domain(self, tier, qemu, **env_extra):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.base / "home"),
               "XDG_CONFIG_HOME": str(self.base / "config"), "XDG_RUNTIME_DIR": str(self.base / "run"),
               "OMVM_TIER": tier, "OMVM_FAIRPLAY": "0", **env_extra}
        return subprocess.run([sys.executable, str(ROOT / "share" / "libvirt-domain.py"), "macos", str(self.vmdir),
                               str(qemu), str(self.base / "fw.bin"), "1234567890", "42541", "4", "4"],
                              env=env, capture_output=True, text=True)

    def test_identity_qemu_is_matched_by_directory_name_not_substring(self):
        notes = self.base / "omvm-apple-services-notes"
        notes.mkdir()
        lookalikes = (notes / ".." / "q", notes / "qemu-system-aarch64",
                      self.base / "my-omvm-apple-services" / "qemu-system-aarch64")
        for q in lookalikes:
            with self.subTest(qemu=str(q)):
                r = self.run_domain("basic", q)
                self.assertEqual(r.returncode, 0, r.stderr)
        identity = self.base / "opt" / "omvm-apple-services" / "qemu-system-aarch64"
        identity.parent.mkdir(parents=True)
        identity.write_text("")
        link = self.base / "bin-link"
        link.symlink_to(identity)
        for q in (identity, link, self.base / "x" / ".." / "omvm-apple-services" / "qemu-system-aarch64"):
            with self.subTest(qemu=str(q)):
                r = self.run_domain("basic", q)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("basic tier must not use identity QEMU", r.stderr)

    def test_apple_services_needs_the_identity_qemu(self):
        # identity=on on plain qemu-vmapple would only fail at start: refused
        # here, unless omvm virt says an explicit owner's QEMU won.
        r = self.run_domain("apple-services", BASIC_Q)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("apple-services tier needs the identity QEMU", r.stderr)
        r = self.run_domain("apple-services", BASIC_Q, OMVM_OWNER_QEMU="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("identity=on", r.stdout)
        r = self.run_domain("apple-services", APPLE_Q)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_serial_is_at_most_20(self):
        (self.vmdir / "serial").write_text("Z" * 20 + "\n")
        r = self.run_domain("apple-services", APPLE_Q)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(",serial=" + "Z" * 20, r.stdout)
        (self.vmdir / "serial").write_text("Z" * 21 + "\n")
        r = self.run_domain("apple-services", APPLE_Q)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("at most 20", r.stderr)
        self.assertEqual(r.stdout, "")


class OmvmVirtMacTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.h = hz.OmvmEnv(Path(td.name), board=hz.J314C)
        self.d = self.h.vmdir("vm1")

    def virt(self, *args, **env):
        return self.h.run("virt", "vm1", *args, OMVM_FAIRPLAY="0", **env)

    def xml_mac(self):
        return re.findall(r"virtio-net-pci,netdev=net0,mac=([0-9a-fA-F:]+)", self.h.domain_xml("vm1"))[0]

    def test_redefine_keeps_the_old_qemu_mac(self):
        r = self.virt(hz.BUNDLE, "--mode", "remote")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # A VM defined before the a2: scheme: QEMU's MAC, no mac_wifi0.
        derived = self.xml_mac()
        self.assertTrue(derived.startswith("a2:"))
        for f in ("mac_wifi0", "mac_wifi0.source"):
            (self.d / f).unlink()
        p = self.h.domain_path("vm1")
        p.write_text(p.read_text().replace(derived, "52:54:00:aa:bb:cc"))
        r = self.virt()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.xml_mac(), "52:54:00:aa:bb:cc")
        self.assertEqual((self.d / "mac_wifi0").read_text(), "52:54:00:aa:bb:cc\n")
        self.assertEqual((self.d / "mac_wifi0.source").read_text(), "legacy\n")
        self.assertIn("kept its network MAC 52:54:00:aa:bb:cc", r.stdout)
        # ... and through a tier switch.
        r = self.virt("--tier", "apple-services")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.xml_mac(), "52:54:00:aa:bb:cc")

    def test_redefine_never_adds_the_wifi_mac_to_a_guest_that_lacked_it(self):
        # A new VM gets vmapple-cfg.mac-wifi0; a VM whose definition predates
        # it keeps QEMU's default on a basic redefine (guest-visible); a later
        # switch to apple-services sets it.
        r = self.virt(hz.BUNDLE, "--mode", "remote")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        mac = self.xml_mac()
        self.assertIn(f"vmapple-cfg.mac-wifi0={mac}", self.h.domain_xml("vm1"))
        r = self.virt()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"vmapple-cfg.mac-wifi0={mac}", self.h.domain_xml("vm1"))
        p = self.h.domain_path("vm1")
        p.write_text(re.sub(r"""\s*<qemu:arg value=["']-global["']/>\s*<qemu:arg value=["']vmapple-cfg\.mac-wifi0=[^"']*["']/>""",
                            "", p.read_text()))
        self.assertNotIn("mac-wifi0", self.h.domain_xml("vm1"))
        r = self.virt()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("vmapple-cfg.mac-wifi0", self.h.domain_xml("vm1"))
        self.assertEqual(self.xml_mac(), mac)
        r = self.virt("--tier", "apple-services")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("vmapple-cfg.mac-wifi0=", self.h.domain_xml("vm1"))
        # An apple-services guest defined without it (a registered guest from
        # before) keeps QEMU's default on its own redefine too.
        p.write_text(re.sub(r"""\s*<qemu:arg value=["']-global["']/>\s*<qemu:arg value=["']vmapple-cfg\.mac-wifi0=[^"']*["']/>""",
                            "", p.read_text()))
        self.assertIn("identity=on", self.h.domain_xml("vm1"))
        r = self.virt()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("identity=on", self.h.domain_xml("vm1"))
        self.assertNotIn("vmapple-cfg.mac-wifi0", self.h.domain_xml("vm1"))

    def test_check_records_no_mac(self):
        r = self.virt(hz.BUNDLE, "--mode", "remote")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for f in ("mac_wifi0", "mac_wifi0.source"):
            (self.d / f).unlink()
        r = self.virt("--check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((self.d / "mac_wifi0").exists())
        self.assertFalse((self.d / "mac_wifi0.source").exists())

    def test_failed_define_puts_the_pin_back(self):
        r = self.virt(hz.BUNDLE, "--mode", "remote")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        before = {f: (self.d / f).read_text() for f in ("mac_wifi0", "mac_wifi0.source")}
        xml = self.h.domain_xml("vm1")
        # vm.json now has a MAC of its own: an apple-services define would take it.
        (self.d / "vm.json").write_text(vm_json(JSON_MAC))
        self.h.define_fails.touch()
        r = self.virt("--tier", "apple-services")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("virsh define failed", r.stderr)
        self.assertEqual({f: (self.d / f).read_text() for f in before}, before)
        self.assertFalse((self.d / "apple_services").exists())
        self.assertEqual(self.h.domain_xml("vm1"), xml)
        # A legacy VM (no pin yet) whose define fails gets no pin either, so the
        # next run still finds and keeps the old MAC.
        for f in ("mac_wifi0", "mac_wifi0.source"):
            (self.d / f).unlink()
        r = self.virt()
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((self.d / "mac_wifi0").exists())
        self.assertFalse((self.d / "mac_wifi0.source").exists())


if __name__ == "__main__":
    unittest.main()
