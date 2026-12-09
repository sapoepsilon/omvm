#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The apple-services tier (SEP/UID1/FairPlay) is J314c-only and fails closed.

Every omvm path into the tier is gated before anything is cloned, defined or
started: `omvm setup --tier apple-services` (and OMVM_TIER), v2_setup_env (run,
start, setup of a factory-model bundle), `omvm virt` (--tier, the
--experimental flag, OMVM_TIER for a new VM, the VM's own flag file, a legacy
identity=on definition), `omvm tier`, and every path that boots an
apple-services domain (identity=on, or its flag file): `omvm start` /
`restart`, `omvm show`, `omvm mode` (before the guest is shut down), the
watchdog's `stream-host.sh ensure-vm` and `keepalive` (which never leave
libvirt autostart on for it off J314c), and the libvirt prepare hook
(`omvm virt-hook`), which covers starts omvm does not make. The basic tier, `omvm tier NAME basic`
included, works on any supported board. The root helpers
(share/apple-helpers.py) and their installer refuse other boards too. The
GUI's SEP card is covered in test_gui.py.

Host-independent: the board is a device-tree compatible file the test writes
(omvm_harness.omvm_wrapper), read by omvm's own `compatible_words`, so these
pass the same on a J314c, another Mac or an x86_64 box.
"""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import omvm_harness as hz  # noqa: E402

SHARE = hz.SHARE


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


helpers = load("omvm_apple_helpers_gate", SHARE / "apple-helpers.py")

GATE_MSG = "only verified on J314c"
OTHER_BOARDS = {
    "M1 Air": b"apple,j313\0apple,t8103\0apple,arm-platform\0",
    "M2 Air": b"apple,j413\0apple,t8112\0apple,arm-platform\0",
    "16-inch M1 Max": b"apple,j316c\0apple,t6001\0apple,arm-platform\0",
    "14-inch M1 Pro": b"apple,j314s\0apple,t6000\0apple,arm-platform\0",
    "name prefix": b"apple,j314cx\0apple,t6001\0apple,arm-platform\0",
    "name suffix": b"xapple,j314c\0apple,t6001\0",
    # Whitespace inside an entry: compatible entries are exact NUL-separated
    # strings (share/apple-helpers.py's require_supported_board compares them
    # so), not words; the Bash gates must refuse these too.
    "trailing newline": b"apple,j314c\n",
    "trailing space": b"apple,j314c \0apple,t6001\0",
    "leading space": b" apple,j314c\0apple,t6001\0",
    "inside a longer entry": b"vendor apple,j314c x\0apple,t6001\0",
    "empty": b"",
}


def run_bash(base: Path, script: str, env_extra=None):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(base),
           "OMVM_DATA": str(base / "data"), "OMVM_SHARE": str(SHARE), "XDG_CONFIG_HOME": str(base / "config")}
    env.update(env_extra or {})
    probe = f'source {hz.q(hz.omvm_lib(base))}\n{script}'
    return subprocess.run(["bash", "-c", probe], env=env, capture_output=True, text=True)


class CompatibleWordsTests(unittest.TestCase):
    """omvm's NUL reader for a device-tree compatible property."""

    def words(self, data: bytes):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "compatible"
            f.write_bytes(data)
            r = run_bash(Path(td), f'compatible_words {hz.q(f)}; echo "<END>"')
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.split("<END>")[0]

    def test_nul_separated_property_becomes_words(self):
        self.assertEqual(self.words(b"apple,j314c\0apple,t6001\0apple,arm-platform\0"),
                         "apple,j314c apple,t6001 apple,arm-platform ")
        self.assertEqual(self.words(b""), "")
        self.assertEqual(self.words(b"apple,j413"), "apple,j413")


class OmvmBoardGateTests(unittest.TestCase):
    """need_apple_services_board, fed through compatible_words from a file."""

    def gate(self, data, mode=None):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            f = base / "compatible"
            if data is not None:
                f.write_bytes(data)
                if mode is not None:
                    f.chmod(mode)
            return run_bash(base, "need_apple_services_board vm1 && echo PASSED\n",
                            {"OMVM_TEST_DT_COMPAT": str(f)})

    def test_only_j314c_passes(self):
        r = self.gate(hz.J314C)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("PASSED", r.stdout)
        # Trailing NUL or not, J314c anywhere in the list.
        self.assertIn("PASSED", self.gate(b"apple,j314c").stdout)

    def test_other_boards_prefix_suffix_and_empty_fail_closed(self):
        for label, data in OTHER_BOARDS.items():
            with self.subTest(board=label):
                r = self.gate(data)
                self.assertNotEqual(r.returncode, 0)
                self.assertNotIn("PASSED", r.stdout)
                self.assertIn("vm1: the apple-services tier", r.stderr)
                self.assertIn(GATE_MSG, r.stderr)
                self.assertIn("--tier basic", r.stderr)
                # The board named is the first entry (command substitution
                # drops a trailing newline).
                first = data.split(b"\0")[0].decode().rstrip("\n")
                self.assertIn(f"({first or 'unknown, no device tree'})", r.stderr)

    def test_missing_or_unreadable_device_tree_fails_closed(self):
        r = self.gate(None)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unknown, no device tree", r.stderr)
        if os.geteuid() != 0:   # root reads a 000 file anyway
            r = self.gate(hz.J314C, mode=0)
            self.assertNotEqual(r.returncode, 0)
            self.assertNotIn("PASSED", r.stdout)
            self.assertIn("unknown, no device tree", r.stderr)


class OmvmCommandGateTests(unittest.TestCase):
    """Each omvm path into the tier stops on another board before any change."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def env(self, board=hz.J413, **kw):
        return hz.OmvmEnv(self.base, board=board, **kw)

    def assert_gated(self, r, h, name=None):
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(GATE_MSG, r.stderr)
        self.assertNotIn("virsh define", h.calls())
        self.assertNotIn("virsh start", h.calls())
        if name:
            self.assertIn(f"{name}: the apple-services tier", r.stderr)

    @staticmethod
    def existing_vm(h, name, xml_extra="", flag=False):
        d = h.vmdir(name)
        d.mkdir(parents=True)
        for f in ("disk.img", "aux.img.trimmed"):
            (d / f).write_bytes(b"x")
        (d / "vm.json").write_text(hz.make_vm_json(1))
        (d / "guest_user").write_text("testuser\n")
        if flag:
            (d / "apple_services").touch()
        xml = (f"<domain type='kvm'><name>{name}</name><devices><graphics type='vnc'/></devices>"
               f"<qemu:commandline xmlns:qemu='http://libvirt.org/schemas/domain/qemu/1.0'>"
               f"<qemu:arg value='-machine'/><qemu:arg value='uuid=1,aux-ram-share=on{xml_extra}'/>"
               f"</qemu:commandline></domain>")
        h.domain_path(name).write_text(xml)
        return xml

    def test_virt_opt_in_flags_and_new_vm_config_are_gated_before_cloning(self):
        cases = [
            ("flag1", ("--tier", "apple-services"), {}, None),
            ("flag2", ("--tier=apple-services",), {}, None),
            ("flag3", ("--experimental-apple-services",), {}, None),
            ("envtier", (), {"OMVM_TIER": "apple-services"}, None),
            ("cfgtier", (), {}, "OMVM_TIER=apple-services\n"),
        ]
        h = self.env()
        for name, args, env, cfg in cases:
            with self.subTest(vm=name):
                h.set_cfg(cfg or "")
                r = h.run("virt", name, hz.BUNDLE, "--mode", "remote", *args, **env)
                self.assert_gated(r, h, name)
                self.assertFalse(h.vmdir(name).exists())
                self.assertFalse(h.domain_path(name).exists())

    def test_virt_existing_apple_services_vm_is_gated_and_left_untouched(self):
        h = self.env()
        legacy = self.existing_vm(h, "legacy", ",identity=on")
        r = h.run("virt", "legacy", hz.BUNDLE)
        self.assert_gated(r, h, "legacy")
        self.assertEqual(h.domain_xml("legacy"), legacy)
        self.assertFalse((h.vmdir("legacy") / "apple_services").exists())

        flagged = self.existing_vm(h, "flagged", flag=True)
        r = h.run("virt", "flagged", hz.BUNDLE)
        self.assert_gated(r, h, "flagged")
        self.assertEqual(h.domain_xml("flagged"), flagged)
        self.assertTrue((h.vmdir("flagged") / "apple_services").exists())

    def test_virt_on_j314c_honours_explicit_tier_and_flag_file(self):
        h = self.env(board=hz.J314C)
        r = h.run("virt", "vm1", hz.BUNDLE, "--mode", "remote", "--tier", "apple-services")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((h.vmdir("vm1") / "apple_services").exists())
        self.assertIn("<tier>apple-services</tier>", h.domain_xml("vm1"))
        self.assertIn("identity=on", h.domain_xml("vm1"))
        # A plain redefine keeps the VM's own tier, whatever OMVM_TIER says.
        r = h.run("virt", "vm1", OMVM_TIER="basic")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("<tier>apple-services</tier>", h.domain_xml("vm1"))
        # --no-experimental-apple-services / --tier basic turn it off.
        for args in (("--no-experimental-apple-services",), ("--tier", "basic")):
            with self.subTest(args=args):
                (h.vmdir("vm1") / "apple_services").touch()
                r = h.run("virt", "vm1", *args)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertFalse((h.vmdir("vm1") / "apple_services").exists())
                self.assertIn("<tier>basic</tier>", h.domain_xml("vm1"))
                self.assertNotIn("identity=on", h.domain_xml("vm1"))
        r = h.run("virt", "vm1", "--experimental-apple-services")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((h.vmdir("vm1") / "apple_services").exists())
        self.assertIn("<tier>apple-services</tier>", h.domain_xml("vm1"))

    def test_virt_conflicting_tier_options_are_refused(self):
        h = self.env(board=hz.J314C)
        for args in (("--experimental-apple-services", "--tier", "basic"),
                     ("--no-experimental-apple-services", "--tier", "apple-services")):
            with self.subTest(args=args):
                r = h.run("virt", "vm1", hz.BUNDLE, *args)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("conflicting options", r.stderr)
                self.assertFalse(h.vmdir("vm1").exists())

    def test_virt_on_j314c_keeps_a_legacy_identity_definition_and_writes_its_flag(self):
        h = self.env(board=hz.J314C)
        self.existing_vm(h, "legacy", ",identity=on")
        r = h.run("virt", "legacy")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("kept its experimental Apple services", r.stdout)
        self.assertTrue((h.vmdir("legacy") / "apple_services").exists())
        self.assertIn("<tier>apple-services</tier>", h.domain_xml("legacy"))
        # An existing basic definition stays basic under OMVM_TIER=apple-services.
        self.existing_vm(h, "plain")
        r = h.run("virt", "plain", OMVM_TIER="apple-services")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("<tier>basic</tier>", h.domain_xml("plain"))
        self.assertFalse((h.vmdir("plain") / "apple_services").exists())

    def test_setup_is_gated_before_host_work(self):
        h = self.env()
        for args, env in ((("--tier", "apple-services"), {}), (("--tier=apple-services",), {}),
                          (("--experimental-apple-services",), {}), ((), {"OMVM_TIER": "apple-services"})):
            with self.subTest(args=args, env=env):
                r = h.run("setup", *args, **env)
                self.assert_gated(r, h)
                self.assertNotIn("no restored bundle", r.stderr)
        # On J314c the gate lets it through to the next check.
        h2 = self.sub("j314c", hz.J314C)
        r = h2.run("setup", "--tier", "apple-services")
        self.assertNotIn(GATE_MSG, r.stderr)
        self.assertIn("no restored bundle", r.stderr)
        # --tier basic never consults the board.
        r = h.run("setup", "--tier", "basic")
        self.assertNotIn(GATE_MSG, r.stderr)
        self.assertIn("no restored bundle", r.stderr)

    def sub(self, label, board, **kw):
        d = self.base / label
        d.mkdir()
        return hz.OmvmEnv(d, board=board, **kw)

    def v2_env(self, board, version=2):
        return self.sub(f"v2-{board is hz.J314C}-{version}", board, vm_json=hz.make_vm_json(version))

    def test_v2_setup_env_gates_a_factory_bundle_only(self):
        h = self.v2_env(hz.J413)
        probe = f'v2_setup_env {hz.q(h.bundle)} apple-services && echo RETURNED'
        r = run_bash(h.base, probe, {"OMVM_TEST_DT_COMPAT": str(h.dt)})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(GATE_MSG, r.stderr)
        # A legacy (v1) bundle needs no identity QEMU: no gate, nothing set.
        h1 = self.v2_env(hz.J413, version=1)
        r = run_bash(h1.base, f'v2_setup_env {hz.q(h1.bundle)} apple-services && echo "RETURNED ${{QEMU_BIN:-none}}"',
                     {"OMVM_TEST_DT_COMPAT": str(h1.dt)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("RETURNED none", r.stdout)
        # ... but it says the tier is not applied (as `omvm gui` does).
        self.assertIn("legacy (v1) restore: it runs in the basic tier", r.stdout)
        r = run_bash(h1.base, f'v2_setup_env {hz.q(h1.bundle)} basic', {"OMVM_TEST_DT_COMPAT": str(h1.dt)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("legacy (v1) restore", r.stdout)
        # OMVM_TIER=apple-services resolved inside v2_setup_env is gated too.
        r = run_bash(h.base, f'v2_setup_env {hz.q(h.bundle)} && echo RETURNED',
                     {"OMVM_TEST_DT_COMPAT": str(h.dt), "OMVM_TIER": "apple-services"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(GATE_MSG, r.stderr)
        # On J314c it goes on to the identity QEMU check.
        hj = self.v2_env(hz.J314C)
        r = run_bash(hj.base, f'v2_setup_env {hz.q(hj.bundle)} apple-services',
                     {"OMVM_TEST_DT_COMPAT": str(hj.dt), "OMVM_APPLE_QEMU": str(hj.base / "missing-q")})
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn(GATE_MSG, r.stderr)
        self.assertIn("missing-q", r.stderr)

    def test_v2_setup_env_takes_the_ecid_serial_when_guest_serial_is_blank(self):
        aq = self.base / "apple-qemu" / "qemu-system-aarch64"
        hz.write_executable(aq, "#!/usr/bin/env bash\nexit 0\n")
        for label, content in (("empty", ""), ("blank", "  \n"), ("given", "C02ABCDEF\n")):
            with self.subTest(serial=label):
                h = self.sub(f"serial-{label}", hz.J314C, vm_json=hz.make_vm_json(2))
                (h.bundle / "guest" / "serial").write_text(content)
                r = run_bash(h.base, f'v2_setup_env {hz.q(h.bundle)} apple-services && echo "SERIAL=$OMVM_V2_SERIAL"',
                             {"OMVM_TEST_DT_COMPAT": str(h.dt), "OMVM_APPLE_QEMU": str(aq)})
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                serial = r.stdout.split("SERIAL=")[1].strip()
                self.assertRegex(serial, r"^[A-Z0-9]{1,20}$")
                if label == "given":
                    self.assertEqual(serial, "C02ABCDEF")

    def test_run_and_start_of_a_factory_bundle_are_gated(self):
        h = self.v2_env(hz.J413)
        r = h.run("run", hz.BUNDLE, "--", "true", OMVM_TIER="apple-services")
        self.assert_gated(r, h)
        self.assertNotIn("vm-job.sh", h.calls())
        r = h.run("start", "tmp1", hz.BUNDLE, OMVM_TIER="apple-services")
        self.assert_gated(r, h)
        self.assertNotIn("vm-run.sh", h.calls())

    def test_tier_command_is_gated_before_stopping_anything(self):
        h = self.env()
        self.existing_vm(h, "vm1")
        (h.domains / "vm1.state").write_text("running\n")
        r = h.run("tier", "vm1", "apple-services")
        self.assert_gated(r, h, "vm1")
        self.assertNotIn("virsh shutdown", h.calls())
        self.assertNotIn("systemctl --user stop", h.calls())
        self.assertFalse((h.vmdir("vm1") / "apple_services").exists())
        self.assertEqual(h.state("vm1"), "running")
        # `omvm tier`'s own gate, not only the one inside its `omvm virt
        # --check` preflight: refused at once (no preflight message), ...
        self.assertNotIn("cannot be redefined", r.stderr)
        self.assertNotIn("virt vm1 --tier", h.calls())
        # ... and before the "already in that tier" no-op, so even a VM that
        # is already in the tier is refused here, not reported as fine.
        self.existing_vm(h, "inside", ",identity=on", flag=True)
        h.set_state("inside", "running")
        r = h.run("tier", "inside", "apple-services")
        self.assert_gated(r, h, "inside")
        self.assertNotIn("already in the apple-services tier", r.stdout)
        self.assertEqual(h.state("inside"), "running")
        r = h.run("tier", "vm1", "bogus")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("usage: omvm tier NAME basic|apple-services", r.stderr)

    def test_tier_basic_works_on_another_board(self):
        # The way back out of the tier needs no board: a running identity=on
        # VM on an M2 is shut down, redefined basic and started again.
        h = self.env()
        self.existing_vm(h, "legacy", ",identity=on", flag=True)
        h.set_state("legacy", "running")
        r = h.run("tier", "legacy", "basic", OMVM_FAIRPLAY="0")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn(GATE_MSG, r.stderr)
        self.assertNotIn("identity=on", h.domain_xml("legacy"))
        self.assertFalse((h.vmdir("legacy") / "apple_services").exists())
        self.assertEqual(h.state("legacy"), "running")
        self.assertIn("virsh start legacy", h.calls())

    def test_virt_gate_comes_before_any_other_check(self):
        # The early gate in `omvm virt`: before the image is even looked up
        # (the later, per-VM gate alone would say "no such image" first).
        h = self.env()
        for args in (("--tier", "apple-services"), ("--experimental-apple-services",)):
            with self.subTest(args=args):
                r = h.run("virt", "newvm", "no-such-image", *args)
                self.assert_gated(r, h, "newvm")
                self.assertNotIn("no such image", r.stderr)

    def test_tier_command_on_j314c_switches_an_off_vm(self):
        h = self.env(board=hz.J314C)
        self.existing_vm(h, "vm1")
        r = h.run("tier", "vm1", "apple-services")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("apple-services tier (it was off and stays off)", r.stdout)
        self.assertTrue((h.vmdir("vm1") / "apple_services").exists())
        self.assertIn("<tier>apple-services</tier>", h.domain_xml("vm1"))
        self.assertNotIn("virsh start", h.calls())

    def test_start_of_an_identity_domain_is_gated(self):
        h = self.env()
        self.existing_vm(h, "legacy", ",identity=on")
        r = h.run("start", "legacy")
        self.assert_gated(r, h, "legacy")
        # A basic domain starts on any board.
        self.existing_vm(h, "plain")
        r = h.run("start", "plain")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("virsh start plain", h.calls())
        # And the identity domain starts on J314c.
        hj = self.sub("j", hz.J314C)
        self.existing_vm(hj, "legacy", ",identity=on")
        r = hj.run("start", "legacy")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("virsh start legacy", hj.calls())

    def test_restart_of_an_identity_domain_is_gated(self):
        h = self.env()
        self.existing_vm(h, "legacy", ",identity=on")
        h.set_state("legacy", "running")
        h.active_units.write_text("omvm-vm@legacy.timer\n")
        r = h.run("restart", "legacy")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(GATE_MSG, r.stderr)
        self.assertNotIn("virsh start", h.calls())
        # Gated before the stop: the guest and its watchdog are untouched.
        self.assertEqual(h.state("legacy"), "running")
        self.assertNotIn("virsh shutdown", h.calls())
        self.assertNotIn("systemctl --user stop", h.calls())
        self.assertIn("omvm-vm@legacy.timer", h.units("active"))
        # The flag file alone gates it the same way.
        self.existing_vm(h, "flagged", flag=True)
        h.set_state("flagged", "running")
        r = h.run("restart", "flagged")
        self.assert_gated(r, h, "flagged")
        self.assertEqual(h.state("flagged"), "running")
        self.assertNotIn("virsh shutdown", h.calls())

    def test_start_of_a_flagged_domain_is_gated(self):
        # The flag file alone (a definition that lost identity=on) is enough.
        h = self.env()
        self.existing_vm(h, "flagged", flag=True)
        r = h.run("start", "flagged")
        self.assert_gated(r, h, "flagged")

    def test_show_of_an_identity_domain_is_gated(self):
        h = self.env()
        self.existing_vm(h, "legacy", ",identity=on")
        r = h.run("show", "legacy")
        self.assert_gated(r, h, "legacy")
        self.assertEqual(h.state("legacy"), "shut off")
        self.existing_vm(h, "flagged", flag=True)
        r = h.run("show", "flagged")
        self.assert_gated(r, h, "flagged")

    def test_mode_switch_of_an_identity_domain_is_gated_before_the_shutdown(self):
        h = self.env()
        self.existing_vm(h, "legacy", ",identity=on")
        h.set_state("legacy", "running")
        before = h.domain_xml("legacy")
        gated = 0
        for m in ("local", "remote"):
            with self.subTest(mode=m):
                r = h.run("mode", m, "legacy")
                if "already in" in r.stdout:   # the fake domain's own mode: nothing to do
                    self.assertEqual(r.returncode, 0, r.stderr)
                    continue
                gated += 1
                self.assert_gated(r, h, "legacy")
                self.assertNotIn("virsh shutdown", h.calls())
                self.assertNotIn("systemctl --user stop", h.calls())
                self.assertEqual(h.state("legacy"), "running")
                self.assertEqual(h.domain_xml("legacy"), before)
                self.assertEqual(list(h.vmdir("legacy").glob("domain-*.xml")), [])
        self.assertEqual(gated, 1)


class StreamHostWatchdogGateTests(unittest.TestCase):
    """share/stream-host.sh: ensure-vm (omvm-vm@NAME.timer's check, which
    starts a stopped VM) and keepalive (which turns libvirt autostart on)
    refuse an apple-services domain (identity=on, or its flag file) off J314c,
    with the script's own board matcher, and keep libvirt autostart, which
    starts a domain with no gate at all, off for it."""

    DISPATCH = '\ncase "${1:-}" in\n'

    def run_stream(self, board, vm, verb="ensure-vm", state=None, autostart=None):
        """(result, calls, state, autostart, enabled units) of
        `stream-host.sh VERB VM` on a host with this device tree, with the
        domains legacy (identity=on), flagged (flag file only) and plain."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            h = hz.OmvmEnv(base, board=board)
            OmvmCommandGateTests.existing_vm(h, "legacy", ",identity=on")
            OmvmCommandGateTests.existing_vm(h, "flagged", flag=True)
            OmvmCommandGateTests.existing_vm(h, "plain")
            if state:
                h.set_state(vm, state)
            if autostart:
                (h.domains / f"{vm}.autostart").write_text(autostart + "\n")
            src = (SHARE / "stream-host.sh").read_text()
            self.assertEqual(src.count(self.DISPATCH), 1)
            head, sep, tail = src.partition(self.DISPATCH)
            # Only where the device tree lives changes: the script's own
            # matcher reads the test's file.
            override = ('dt_compatible_file() { [ -r "${OMVM_TEST_DT_COMPAT:-}" ] || return 1; '
                        'echo "$OMVM_TEST_DT_COMPAT"; }\n')
            script = base / "stream-host-under-test.sh"
            hz.write_executable(script, head + "\n" + override + sep + tail)
            for f in ("libvirt-mode.py",):
                (base / f).symlink_to(SHARE / f)
            # The watchdog's virtqemud probe: one is "running"; linger is on.
            extra = base / "extra-bin"
            hz.write_executable(extra / "pgrep", "#!/usr/bin/env bash\nexit 0\n")
            hz.write_executable(extra / "loginctl", "#!/usr/bin/env bash\necho yes\n")
            env = h.env()
            env["PATH"] = f"{extra}:{env['PATH']}"
            env["USER"] = "omvmtest"
            r = subprocess.run([str(script), verb, vm], env=env, capture_output=True, text=True, timeout=60)
            auto = h.domains / f"{vm}.autostart"
            return (r, h.calls(), h.state(vm), auto.read_text().strip() if auto.exists() else "disable",
                    h.units("enabled"))

    def test_apple_services_domain_is_not_started_off_j314c(self):
        for label, board in (("M2 Air", hz.J413), ("no device tree", None)):
            for vm in ("legacy", "flagged"):
                with self.subTest(board=label, vm=vm):
                    r, calls, state, auto, _ = self.run_stream(board, vm)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn(GATE_MSG, r.stderr)
                    self.assertIn(f"{vm}: the apple-services tier", r.stderr)
                    self.assertNotIn("virsh start", calls)
                    self.assertEqual(state, "shut off")
                    self.assertEqual(auto, "disable")

    def test_the_watchdogs_own_board_matcher_fails_closed(self):
        # The script has its own copy of the matcher: every non-J314c board,
        # prefix, suffix and whitespace variant included, is refused.
        for label, data in OTHER_BOARDS.items():
            with self.subTest(board=label):
                r, calls, state, _, _ = self.run_stream(data, "legacy")
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(GATE_MSG, r.stderr)
                self.assertNotIn("virsh start", calls)
                self.assertEqual(state, "shut off")

    def test_autostarted_domain_off_j314c_loses_autostart(self):
        # libvirt autostart booted it before the watchdog ran: the watchdog
        # never counts it as fine, turns autostart off, and says so; it does
        # not kill the guest.
        r, calls, state, auto, _ = self.run_stream(hz.J413, "legacy", state="running", autostart="enable")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(GATE_MSG, r.stderr)
        self.assertIn("legacy is running although this board may not run it", r.stderr)
        self.assertEqual(auto, "disable")
        self.assertEqual(state, "running")
        for call in ("virsh start", "virsh destroy", "virsh shutdown"):
            self.assertNotIn(call, calls)

    def test_basic_domain_starts_anywhere_and_apple_services_on_j314c(self):
        r, calls, state, _, _ = self.run_stream(hz.J413, "plain")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(state, "running")
        for vm in ("legacy", "flagged"):
            with self.subTest(vm=vm):
                r, calls, state, auto, _ = self.run_stream(hz.J314C, vm, autostart="enable")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(state, "running")
                self.assertEqual(auto, "enable")
        # Already running on J314c: nothing to do.
        r, calls, state, _, _ = self.run_stream(hz.J314C, "legacy", state="running")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("virsh start", calls)

    def test_keepalive_never_turns_autostart_on_off_j314c(self):
        for vm in ("legacy", "flagged"):
            with self.subTest(vm=vm):
                r, calls, state, auto, enabled = self.run_stream(hz.J413, vm, verb="keepalive", autostart="enable")
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(GATE_MSG, r.stderr)
                self.assertIn("keepalive refused", r.stderr)
                self.assertEqual(auto, "disable")
                self.assertNotIn(f"omvm-vm@{vm}.timer", enabled)
                self.assertNotIn("virsh start", calls)
        # A basic VM, and an apple-services one on J314c, get both.
        for board, vm in ((hz.J413, "plain"), (hz.J314C, "legacy")):
            with self.subTest(vm=vm):
                r, calls, state, auto, enabled = self.run_stream(board, vm, verb="keepalive")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(auto, "enable")
                self.assertIn(f"omvm-vm@{vm}.timer", enabled)


class LibvirtHookGateTests(unittest.TestCase):
    """`omvm virt-hook NAME prepare begin`: libvirt aborts a start whose
    prepare hook fails, so the gate also covers starts omvm does not make
    (libvirt autostart, virt-manager, a bare virsh start)."""

    def hook(self, board, name, xml, flag=False):
        with tempfile.TemporaryDirectory() as td:
            h = hz.OmvmEnv(Path(td), board=board)
            if flag:
                h.vmdir(name).mkdir(parents=True)
                (h.vmdir(name) / "apple_services").touch()
            return subprocess.run([str(h.omvm), "virt-hook", name, "prepare", "begin", "-"], input=xml,
                                  env=h.env(), capture_output=True, text=True, timeout=60)

    def test_prepare_refuses_an_apple_services_domain_off_j314c(self):
        identity = "<domain><qemu:arg value='uuid=1,aux-ram-share=on,identity=on'/></domain>"
        plain = "<domain><qemu:arg value='uuid=1,aux-ram-share=on'/></domain>"
        for label, xml, flag in (("identity=on", identity, False), ("flag file", plain, True)):
            with self.subTest(domain=label):
                r = self.hook(hz.J413, "vm1", xml, flag)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("vm1: the apple-services tier", r.stderr)
                self.assertIn(GATE_MSG, r.stderr)
                r = self.hook(hz.J314C, "vm1", xml, flag)
                self.assertEqual(r.returncode, 0, r.stderr)
        r = self.hook(hz.J413, "vm1", plain)
        self.assertEqual(r.returncode, 0, r.stderr)
        # Only prepare gates: a domain that is already going is not stopped by
        # the later events.
        with tempfile.TemporaryDirectory() as td:
            h = hz.OmvmEnv(Path(td), board=hz.J413)
            r = subprocess.run([str(h.omvm), "virt-hook", "vm1", "started", "begin", "-"], input=identity,
                               env=h.env(), capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)


class RootHelperBoardTests(unittest.TestCase):
    def test_root_helpers_refuse_other_boards(self):
        with tempfile.TemporaryDirectory() as td:
            dt = Path(td)
            with patch.object(helpers, "DEVICE_TREE", dt):
                with self.assertRaisesRegex(helpers.Failure, r"unsupported board \(unknown, no device tree\).*J314c"):
                    helpers.require_supported_board()
                for label, data in OTHER_BOARDS.items():
                    with self.subTest(board=label):
                        (dt / "compatible").write_bytes(data)
                        with self.assertRaisesRegex(helpers.Failure, "J314c"):
                            helpers.require_supported_board()
                (dt / "compatible").write_bytes(b"apple,j413\0apple,t8112\0apple,arm-platform\0")
                with self.assertRaisesRegex(helpers.Failure, r"unsupported board \(apple,j413\).*J314c"):
                    helpers.require_supported_board()
                (dt / "compatible").write_bytes(b"")
                with self.assertRaisesRegex(helpers.Failure, r"\(unknown, no device tree\)"):
                    helpers.require_supported_board()
                if os.geteuid() != 0:
                    (dt / "compatible").write_bytes(hz.J314C)
                    (dt / "compatible").chmod(0)
                    with self.assertRaisesRegex(helpers.Failure, r"\(unknown, no device tree\)"):
                        helpers.require_supported_board()
                    (dt / "compatible").chmod(0o644)
                (dt / "compatible").write_bytes(hz.J314C)
                helpers.require_supported_board()

    def test_provider_checks_the_board_before_anything_else(self):
        with tempfile.TemporaryDirectory() as td:
            dt = Path(td)
            (dt / "compatible").write_bytes(b"apple,j313\0apple,t8103\0")
            with patch.object(helpers, "DEVICE_TREE", dt), \
                 patch.object(helpers, "validate", side_effect=AssertionError("validate ran")), \
                 patch.object(helpers, "command", side_effect=AssertionError("command ran")):
                with self.assertRaisesRegex(helpers.Failure, "J314c"):
                    helpers.ensure_provider({})



class BoardConstantParityTests(unittest.TestCase):
    """The verified board is written in four places (omvm, the watchdog's own
    copy of the matcher, the root helpers and the status reader). A second
    verified board has to change all of them: this fails until it does."""

    def test_every_copy_names_the_same_board(self):
        import re
        root = SHARE.parent
        found = {
            "bin/omvm": re.findall(r"^APPLE_SERVICES_BOARD=(\S+)$", (root / "bin" / "omvm").read_text(), re.M),
            "share/stream-host.sh": re.findall(r"^APPLE_SERVICES_BOARD=(\S+)$", (SHARE / "stream-host.sh").read_text(), re.M),
            "share/apple-helpers.py": re.findall(r"^SUPPORTED_BOARD = b'([^']+)'$", (SHARE / "apple-helpers.py").read_text(), re.M),
            "share/apple-services-status.py": re.findall(r'^APPLE_SERVICES_BOARD = "([^"]+)"$',
                                                         (SHARE / "apple-services-status.py").read_text(), re.M),
        }
        for where, values in found.items():
            with self.subTest(where=where):
                self.assertEqual(values, ["apple,j314c"])


if __name__ == "__main__":
    unittest.main()
