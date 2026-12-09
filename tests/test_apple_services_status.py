#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""`omvm apple-services status NAME` (share/apple-services-status.py).

The readiness behind the GUI's Apple Services card lives in the CLI: the
per-VM identity provider beats the host one (as in libvirt-domain.py), the
tier follows `omvm virt`'s order (OMVM_TIER default included), the tier stays
J314c-only, and a failing `omvm helpers status` means "unknown", never
"not enrolled".
"""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from omvm_harness import omvm_lib  # noqa: E402  bin/omvm's definitions, for `source`
SHARE = ROOT / "share"
SCRIPT = SHARE / "apple-services-status.py"

_spec = importlib.util.spec_from_file_location("omvm_apple_services_status", SCRIPT)
st = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(st)

J314C = "apple,j314c apple,t6001 apple,arm-platform"
OMVM = "/opt/omvm/bin/omvm"
XML_BASIC = "<domain type='kvm'><name>macos</name></domain>"
XML_APPLE = ("<domain type='kvm'><qemu:arg value='uuid=1,identity=on'/>"
             "<qemu:arg value='apple-fairplay-pci,relay-socket=/run/x/relay.sock'/></domain>")


class StatusScriptTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.td = Path(td.name)
        self.vm = "macos"
        self.vm_dir = self.td / "images" / "vms" / self.vm
        self.vm_dir.mkdir(parents=True)
        self.cfg = self.td / "config"
        self.host_provider = self.cfg / "omvm" / "apple-services" / "identity-provider.json"
        self.host_provider.parent.mkdir(parents=True)
        etc, run, dev = self.td / "etc", self.td / "run", self.td / "dev"
        for d in (etc, run, dev):
            d.mkdir()
        self.qemu = self.td / "qemu-system-aarch64"
        self.paths = {
            "sep_conf": etc / "sep-identity.conf",
            "template_json": etc / "apple-helpers.template.json",
            "manifest_json": etc / "apple-helpers.json",
            "sep_sock": run / "sep.sock",
            "uid1_dev": dev / "omvm-uid1-provider",
        }
        self.services_active = True
        self.unit_replies = {}   # unit -> (rc, out, err), overriding services_active
        self.helpers = None   # (rc, out, err) for `omvm helpers status`, None: must not be called
        self.calls = []

    # ---------------------------------------------------------------- fixtures
    def imported(self, provider="host"):
        self.paths["sep_conf"].write_text("SEP_IDENTITY_ALLOW_UID=1000\n")
        self.paths["template_json"].write_text("{}\n")
        self.qemu.write_text("#!/bin/sh\n")
        self.qemu.chmod(0o755)
        if provider in ("host", "both"):
            self.host_provider.write_text("{}\n")
        if provider in ("vm", "both"):
            (self.vm_dir / "identity-provider.json").write_text("{}\n")

    def runtime(self):
        self.paths["sep_sock"].write_text("")
        self.paths["uid1_dev"].write_text("")

    def manifest(self, vms):
        self.paths["manifest_json"].write_text(json.dumps({"vms": {v: {} for v in vms}}))

    def run_fn(self, argv, timeout=30):
        """Strict fake: every command status() may run is listed; anything else fails the test."""
        self.calls.append(list(argv))
        if argv[:2] == ["systemctl", "is-active"] and argv[2] in (
                "omvm-sep-identity.service", "omvm-uid1-provider.service") and len(argv) == 3:
            if argv[2] in self.unit_replies:
                return self.unit_replies[argv[2]]
            return (0, "active", "") if self.services_active else (3, "inactive", "")
        if argv == [OMVM, "helpers", "status", self.vm]:
            if self.helpers is None:
                raise AssertionError("omvm helpers status must not run here")
            return self.helpers
        raise AssertionError(f"unexpected command: {argv}")

    def status(self, *, tier="basic", board=J314C, xml=XML_BASIC):
        return st.status(self.vm, vm_dir=self.vm_dir, tier=tier,
                         board_compatible=board, xml=xml, config_dir=self.cfg,
                         apple_qemu=str(self.qemu), omvm=OMVM, run=self.run_fn, paths=self.paths)

    # ---------------------------------------------------------------- provider precedence
    def test_per_vm_provider_beats_host_provider(self):
        # Only the VM's own provider: imported (no "Import" offered), from the VM.
        self.imported(provider="vm")
        self.runtime()
        self.manifest([self.vm])
        res = self.status()
        self.assertEqual(res["provider"], "vm")
        self.assertTrue(res["imported_ready"])
        self.assertNotIn("identity cert", res["missing"])
        self.assertEqual(res["action"], "enable")
        # Both present: the VM's wins, as in libvirt-domain.py.
        self.host_provider.write_text("{}\n")
        self.assertEqual(self.status()["provider"], "vm")
        # Host only.
        (self.vm_dir / "identity-provider.json").unlink()
        self.assertEqual(self.status()["provider"], "host")
        # Neither: the import is what is missing.
        self.host_provider.unlink()
        res = self.status()
        self.assertIsNone(res["provider"])
        self.assertEqual(res["action"], "import")
        self.assertIn("identity cert", res["missing"])

    # ---------------------------------------------------------------- one piece missing
    def test_each_missing_piece_blocks_readiness_on_its_own(self):
        """Readiness needs every piece: take away one at a time from a ready, enrolled basic VM
        and the card stops offering "Enable SEP" and names exactly that piece."""
        sep, uid1 = "omvm-sep-identity.service", "omvm-uid1-provider.service"
        cases = (
            ("SEP conf", lambda: self.paths["sep_conf"].unlink(), "import", "SEP identity"),
            ("helpers template", lambda: self.paths["template_json"].unlink(), "import", "helpers template"),
            ("identity QEMU", lambda: self.qemu.chmod(0o644), "import", "identity QEMU"),
            ("SEP socket", lambda: self.paths["sep_sock"].unlink(), "enable_blocked", "SEP signer"),
            ("SEP service", lambda: self.unit_replies.update({sep: (3, "inactive", "")}),
             "enable_blocked", "SEP signer"),
            ("SEP service activating", lambda: self.unit_replies.update({sep: (0, "activating", "")}),
             "enable_blocked", "SEP signer"),
            ("UID1 device", lambda: self.paths["uid1_dev"].unlink(), "enable_blocked", "UID1 provider"),
            ("UID1 service", lambda: self.unit_replies.update({uid1: (3, "inactive", "")}),
             "enable_blocked", "UID1 provider"),
        )
        for label, take_away, action, piece in cases:
            with self.subTest(missing=label):
                self.unit_replies = {}
                self.imported()
                self.runtime()
                self.manifest([self.vm])
                self.assertEqual(self.status()["action"], "enable")
                take_away()
                res = self.status()
                self.assertEqual(res["action"], action)
                self.assertEqual(res["missing"], [piece])
                self.assertEqual(res["imported_ready"], action != "import")
                self.assertFalse(res["runtime_ready"] and res["imported_ready"])

    def test_enroll_and_import_are_actionable(self):
        self.imported()
        self.runtime()
        self.manifest([])
        res = self.status()
        self.assertEqual(res["action"], "enroll")
        self.assertIs(res["actionable"], True)
        self.paths["sep_conf"].unlink()
        res = self.status()
        self.assertEqual(res["action"], "import")
        self.assertIs(res["actionable"], True)

    # ---------------------------------------------------------------- tier precedence
    def test_tier_follows_omvm_virt_order(self):
        self.imported()
        self.runtime()
        self.manifest([self.vm])
        # A new VM (no definition, no disk) takes OMVM_TIER (omvm_tier: env, gui.env, default basic).
        self.assertEqual(self.status(tier="apple-services", xml="")["tier"], "apple-services")
        self.assertEqual(self.status(tier="basic", xml="")["tier"], "basic")
        # A defined VM keeps its own tier: a global OMVM_TIER never changes it.
        res = self.status(tier="apple-services")
        self.assertEqual(res["tier"], "basic")
        self.assertEqual(res["action"], "enable")
        # Its flag file makes it apple-services, whatever OMVM_TIER says; the card notes the
        # definition still lacks the identity device until the next redefine.
        (self.vm_dir / "apple_services").touch()
        res = self.status(tier="basic")
        self.assertEqual(res["tier"], "apple-services")
        self.assertEqual(res["action"], "disable")
        self.assertIn("next `omvm virt` makes it apple-services", res["subtitle"])
        (self.vm_dir / "apple_services").unlink()
        # identity=on in a definition from before the flag file (legacy) keeps the tier.
        res = self.status(xml=XML_APPLE)
        self.assertEqual(res["tier"], "apple-services")
        self.assertEqual(res["badge_kind"], "success")
        self.assertEqual(self.status()["tier"], "basic")

    def test_disk_without_definition_is_basic_like_omvm_virt(self):
        # After `omvm virt rm` (which keeps the disk) cmd_virt treats the VM as existing:
        # `[ -n "$old_xml" ] || [ "$fresh" = 0 ]` makes it basic whatever OMVM_TIER says.
        self.imported()
        self.runtime()
        self.manifest([self.vm])
        (self.vm_dir / "disk.img").write_bytes(b"")
        res = self.status(tier="apple-services", xml="")
        self.assertEqual(res["tier"], "basic")
        self.assertEqual(res["badge_text"], "Basic")
        self.assertTrue(res["has_disk"])
        self.assertIsNone(res["defined_tier"])
        self.assertEqual(res["action"], "not_defined")   # `omvm tier` needs a libvirt VM
        self.assertEqual(self.status(tier="basic", xml="")["tier"], "basic")
        # Its flag file still makes it apple-services.
        (self.vm_dir / "apple_services").touch()
        self.assertEqual(self.status(tier="basic", xml="")["tier"], "apple-services")
        (self.vm_dir / "apple_services").unlink()
        # cmd_virt tests `-f`: a disk.img that is not a regular file is still a new VM.
        (self.vm_dir / "disk.img").unlink()
        (self.vm_dir / "disk.img").mkdir()
        res = self.status(tier="apple-services", xml="")
        self.assertEqual(res["tier"], "apple-services")
        self.assertFalse(res["has_disk"])

    def test_next_tier_order(self):
        for tier in st.TIERS:
            with self.subTest(tier=tier):
                self.assertEqual(st.next_tier(tier, False, False, False, False), tier)
                self.assertEqual(st.next_tier(tier, False, False, True, False), "basic")
                self.assertEqual(st.next_tier(tier, False, False, False, True), "basic")
                self.assertEqual(st.next_tier(tier, True, False, True, True), "apple-services")
                self.assertEqual(st.next_tier(tier, False, True, True, True), "apple-services")

    # ---------------------------------------------------------------- J314c gate
    def test_other_boards_are_not_offerable(self):
        self.imported()
        self.runtime()
        self.manifest([self.vm])
        for board in ("apple,j313 apple,t8103 apple,arm-platform",   # M1 Air
                      "apple,j316c apple,t6001 apple,arm-platform",  # 16-inch M1 Max
                      ""):                                            # no device tree
            with self.subTest(board=board):
                res = self.status(board=board)
                self.assertEqual(res["action"], "unsupported")
                self.assertFalse(res["actionable"])
                self.assertFalse(res["board_ok"])
                self.assertIn("J314c", res["subtitle"])
                # A VM already in the tier (flag file) elsewhere is only offered the way back.
                (self.vm_dir / "apple_services").touch()
                res = self.status(board=board)
                (self.vm_dir / "apple_services").unlink()
                self.assertEqual(res["action"], "disable")
                self.assertEqual(res["badge_kind"], "warning")
                # A new VM with OMVM_TIER=apple-services elsewhere: the way back (disable)
                # needs a libvirt definition first, so nothing is offered at all.
                res = self.status(board=board, tier="apple-services", xml="")
                self.assertEqual(res["action"], "not_defined")
                self.assertFalse(res["actionable"])
                res = self.status(board=board, xml=XML_APPLE)
                self.assertEqual(res["action"], "disable")
        # "j314c" must match a whole compatible string.
        self.assertEqual(self.status(board="apple,j314cx apple,t6001")["action"], "unsupported")
        self.assertTrue(self.status()["board_ok"])

    # ---------------------------------------------------------------- enrolment
    def test_helpers_status_failure_is_unknown_not_unenrolled(self):
        self.imported()
        self.runtime()
        self.paths["manifest_json"].write_text("not json (unreadable to this user)")
        for rc, out, err in ((124, "", "timed out after 10s"),
                             (1, "", "sudo: a password is required"),
                             (127, "", "omvm: No such file or directory")):
            with self.subTest(err=err):
                self.helpers = (rc, out, err)
                res = self.status()
                self.assertIsNone(res["enrolled"])
                self.assertEqual(res["action"], "unknown")
                self.assertFalse(res["actionable"])
                self.assertIn(err, res["subtitle"])
                self.assertIn("Enrolled ?", res["details"])
                # In the apple-services tier the way back stays open, with the doubt shown.
                res = self.status(xml=XML_APPLE)
                self.assertEqual(res["action"], "disable")
                self.assertIn("enrolment unknown", res["subtitle"])
        # Only `omvm helpers status NAME`, never sudo on the helper directly.
        helper_calls = [c for c in self.calls if "systemctl" not in c]
        self.assertTrue(helper_calls)
        self.assertTrue(all(c == [OMVM, "helpers", "status", self.vm] for c in helper_calls), helper_calls)

    @unittest.skipIf(os.geteuid() == 0, "root reads a mode-000 file")
    def test_root_only_manifest_asks_helpers_status(self):
        # The real manifest is root-only (0600): reading it raises PermissionError.
        self.imported()
        self.runtime()
        self.manifest([self.vm])
        self.paths["manifest_json"].chmod(0)
        self.addCleanup(self.paths["manifest_json"].chmod, 0o600)
        self.helpers = (0, "ready", "")
        res = self.status()
        self.assertIs(res["enrolled"], True)
        self.assertIs(res["checks"]["helpers_ready"], True)
        self.assertEqual(res["action"], "enable")
        self.assertIn([OMVM, "helpers", "status", self.vm], self.calls)
        self.helpers = (1, "", "sudo: a password is required")
        res = self.status()
        self.assertIsNone(res["enrolled"])
        self.assertEqual(res["action"], "unknown")

    def test_helpers_status_messages(self):
        self.imported()
        self.runtime()
        self.paths["manifest_json"].write_text("not json")
        self.helpers = (1, "", "omvm helpers: VM is not configured for Linux helpers")
        res = self.status()
        self.assertIs(res["enrolled"], False)
        self.assertEqual(res["action"], "enroll")
        self.helpers = (1, "Linux helpers unavailable: helper service is not running", "")
        res = self.status()
        self.assertIs(res["enrolled"], True)
        self.assertEqual(res["action"], "enable")
        self.assertIs(res["checks"]["helpers_ready"], False)
        self.helpers = (0, "ready", "")
        res = self.status()
        self.assertIs(res["checks"]["helpers_ready"], True)
        self.assertEqual(res["action"], "enable")
        self.helpers = (1, "", "sudo: a password is required")
        res = self.status()
        self.assertIsNone(res["enrolled"])
        self.assertIsNone(res["checks"]["helpers_ready"])

    def test_helpers_ready_is_unknown_when_the_manifest_answered(self):
        # A readable manifest settles enrolment without asking the helpers, so
        # whether they are ready is unknown (None), never a false "no".
        self.imported()
        self.runtime()
        self.manifest([self.vm])
        res = self.status()
        self.assertIs(res["enrolled"], True)
        self.assertIsNone(res["checks"]["helpers_ready"])
        self.assertNotIn("uid1_ko", res["checks"])

    def test_readable_manifest_and_no_manifest_skip_helpers_status(self):
        self.imported()
        self.runtime()
        self.assertEqual(self.status()["action"], "enroll")   # no manifest: nothing enrolled
        self.manifest(["other"])
        self.assertEqual(self.status()["action"], "enroll")
        self.manifest([self.vm])
        self.assertEqual(self.status()["action"], "enable")
        self.services_active = False
        res = self.status()
        self.assertEqual(res["action"], "enable_blocked")
        self.assertFalse(res["actionable"])

    def test_non_executable_apple_qemu_is_not_imported(self):
        self.imported()
        self.runtime()
        self.manifest([self.vm])
        self.qemu.chmod(0o644)
        res = self.status()
        self.assertFalse(res["checks"]["apple_qemu"])
        self.assertIn("identity QEMU", res["missing"])
        self.assertFalse(res["imported_ready"])
        self.assertEqual(res["action"], "import")
        self.assertIn("QEMU no", res["details"])
        self.qemu.unlink()
        self.assertEqual(self.status()["action"], "import")
        self.qemu.mkdir()   # a directory is never the identity QEMU, even if searchable
        self.assertFalse(self.status()["checks"]["apple_qemu"])

    def test_serial_ok_only_with_a_non_empty_serial(self):
        self.imported()
        self.runtime()
        self.manifest([self.vm])
        res = self.status(xml=XML_APPLE)
        self.assertEqual(res["badge_kind"], "success")
        self.assertNotIn("serial ok", res["subtitle"])
        (self.vm_dir / "serial").write_text("")
        self.assertNotIn("serial ok", self.status(xml=XML_APPLE)["subtitle"])
        (self.vm_dir / "serial").write_text("C02XXXXXXXXX\n")
        res = self.status(xml=XML_APPLE)
        self.assertIn(" · serial ok · ", res["subtitle"])
        self.assertTrue(res["has_serial"])
        # Only in the ready state: a warning subtitle never claims it.
        self.services_active = False
        self.assertNotIn("serial ok", self.status(xml=XML_APPLE)["subtitle"])

    def test_not_a_libvirt_vm_has_no_tier_switch(self):
        self.imported()
        self.runtime()
        self.manifest([self.vm])
        res = self.status(xml="")
        self.assertEqual(res["action"], "not_defined")
        self.assertFalse(res["actionable"])
        self.assertIsNone(res["defined_tier"])


class MainTests(unittest.TestCase):
    """main(): argument parsing, the XML on stdin and the test root override."""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.td = Path(td.name)
        self.vm_dir = self.td / "vms" / "vm1"
        self.vm_dir.mkdir(parents=True)
        self.root = self.td / "root"
        self.calls = []

    def fake_run(self, argv, timeout):
        self.calls.append(list(argv))
        if argv[:2] == ["systemctl", "is-active"]:
            return 3, "inactive", ""
        raise AssertionError(f"unexpected command: {argv}")

    def main(self, *extra, stdin="", tier="basic"):
        argv = ["--vm", "vm1", "--vm-dir", str(self.vm_dir), "--board", "apple,j314c apple,t6001",
                "--config-dir", str(self.td / "config"), "--apple-qemu", str(self.td / "no-qemu"),
                "--omvm", str(self.td / "omvm")]
        if tier is not None:
            argv += ["--tier", tier]
        out = io.StringIO()
        with mock.patch.object(st, "run_cmd", self.fake_run), \
             mock.patch.dict(os.environ, {"OMVM_APPLE_STATUS_ROOT": str(self.root)}), \
             mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
             contextlib.redirect_stdout(out):
            rc = st.main(argv + list(extra))
        return rc, out.getvalue()

    def test_reads_xml_from_stdin_and_prints_one_json_line(self):
        rc, out = self.main(stdin=XML_APPLE)
        self.assertEqual(rc, 0)
        self.assertTrue(out.endswith("\n"))
        self.assertEqual(out.count("\n"), 1)
        res = json.loads(out)
        self.assertEqual(res["vm"], "vm1")
        self.assertEqual(res["defined_tier"], "apple-services")
        self.assertEqual(res["tier"], "apple-services")
        self.assertTrue(res["xml_fairplay"])
        # Only the two service probes ran, through the (patched) run_cmd.
        self.assertEqual(sorted(c[2] for c in self.calls),
                         ["omvm-sep-identity.service", "omvm-uid1-provider.service"])
        # No XML: not defined; the tier is --tier for a new VM.
        res = json.loads(self.main(tier="apple-services")[1])
        self.assertIsNone(res["defined_tier"])
        self.assertEqual(res["tier"], "apple-services")

    def test_tier_choices(self):
        for tier in st.TIERS:
            with self.subTest(tier=tier):
                self.assertEqual(json.loads(self.main(tier=tier)[1])["tier"], tier)
        for bad in ("bogus", "", "Apple-Services"):
            with self.subTest(tier=bad), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as e:
                    self.main(tier=bad)
                self.assertEqual(e.exception.code, 2)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.main(tier=None)   # --tier is required

    def test_root_override_moves_every_host_path(self):
        paths = st.root_paths(str(self.root))
        self.assertEqual(set(paths), set(st.DEFAULT_PATHS))
        for key, path in paths.items():
            self.assertEqual(path, self.root / st.DEFAULT_PATHS[key].lstrip("/"))
        self.assertIsNone(st.root_paths(""))
        # Everything present under the root: imported and the runtime nodes seen.
        for key in ("sep_conf", "template_json", "sep_sock", "uid1_dev"):
            paths[key].parent.mkdir(parents=True, exist_ok=True)
            paths[key].write_text("")
        res = json.loads(self.main()[1])
        for key in ("sep_conf", "template_json", "sep_sock", "uid1_dev"):
            self.assertTrue(res["checks"][key], key)


class OmvmAppleServicesCliTests(unittest.TestCase):
    """bin/omvm's cmd_apple_services: what it passes to the script, end to end.

    Hermetic: OMVM_APPLE_STATUS_ROOT moves /etc/omvm, /run/omvm-identity and
    /dev/omvm-uid1-provider into the test tree, OMVM_APPLE_QEMU points there too,
    `sudo` on PATH is a stub that logs and fails, and the script's `--omvm`
    (`readlink -f "$0"`, $0 = "omvm" under `bash -c`) is a stub in the cwd."""

    def cli(self, board, *, args=("status", "vm1"), xml="", env_tier=None, gui_env="", marker=False,
            disk=False, manifest=None, helpers="exit 1"):
        """bash cmd_apple_services ARGS with a fake board, virsh (dumpxml prints xml) and gui.env.
        manifest: None (absent), or (text, mode). helpers: the stub omvm's shell body."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            stub = base / "bin"
            stub.mkdir()
            log = base / "calls.log"
            (stub / "virsh").write_text(textwrap.dedent(f"""\
                #!/usr/bin/env bash
                while [ $# -gt 0 ]; do case "$1" in -q) shift ;; -c) shift 2 ;; *) break ;; esac; done
                [ "$1 $2 $3" = "dumpxml --inactive vm1" ] || exit 1
                printf '%s' {shlex.quote(xml)}
            """))
            (stub / "systemctl").write_text("#!/usr/bin/env bash\necho inactive; exit 3\n")
            (stub / "sudo").write_text(f'#!/usr/bin/env bash\necho "sudo $*" >>{str(log)!r}\nexit 1\n')
            (base / "omvm").write_text(f'#!/usr/bin/env bash\necho "omvm $*" >>{str(log)!r}\n{helpers}\n')
            for f in (*stub.iterdir(), base / "omvm"):
                f.chmod(0o755)
            (base / "config" / "omvm").mkdir(parents=True)
            (base / "config" / "omvm" / "gui.env").write_text(gui_env)
            vm_dir = base / "data" / "images" / "vms" / "vm1"
            vm_dir.mkdir(parents=True)
            if marker:
                (vm_dir / "apple_services").touch()
            if disk:
                (vm_dir / "disk.img").write_bytes(b"")
            root = base / "hostroot"
            etc = root / "etc" / "omvm"
            etc.mkdir(parents=True)
            if manifest is not None:
                (etc / "apple-helpers.json").write_text(manifest[0])
                (etc / "apple-helpers.json").chmod(manifest[1])
            lib = omvm_lib(base)
            fake = f"printf '%s ' {board}" if board else "return 1"
            probe = f'source "{lib}"\nboard_compatible() {{ {fake}; }}\ncmd_apple_services "$@"\n'
            env = {"PATH": f"{stub}:{Path(sys.executable).parent}:/usr/bin:/bin", "HOME": td, "XDG_CONFIG_HOME": str(base / "config"),
                   "OMVM_DATA": str(base / "data"), "OMVM_SHARE": str(SHARE),
                   "OMVM_APPLE_STATUS_ROOT": str(root),
                   "OMVM_APPLE_QEMU": str(base / "no-apple-qemu")}
            if env_tier is not None:
                env["OMVM_TIER"] = env_tier
            r = subprocess.run(["bash", "-c", probe, "omvm", *args], env=env, cwd=td,
                               capture_output=True, text=True, timeout=60)
            calls = log.read_text().splitlines() if log.exists() else []
            if manifest is not None:
                (etc / "apple-helpers.json").chmod(0o600)
            # Nothing outside the test tree is ever run with privileges.
            self.assertFalse([c for c in calls if c.startswith("sudo")], calls)
            r.calls = calls
            return r

    def test_cli_prints_json_and_follows_omvm_tier(self):
        r = self.cli("apple,j314c apple,t6001")
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertEqual(res["vm"], "vm1")
        self.assertTrue(res["board_ok"])
        self.assertEqual(res["tier"], "basic")
        self.assertEqual(res["action"], "import")
        # A VM not defined yet: OMVM_TIER from gui.env or the environment (omvm_tier).
        res = json.loads(self.cli("apple,j314c", gui_env="OMVM_TIER=apple-services\n").stdout)
        self.assertEqual(res["tier"], "apple-services")
        res = json.loads(self.cli("apple,j314c", env_tier="apple-services").stdout)
        self.assertEqual(res["tier"], "apple-services")
        # A defined VM: its own tier, never the global one.
        res = json.loads(self.cli("apple,j314c", env_tier="apple-services", xml=XML_BASIC).stdout)
        self.assertEqual(res["tier"], "basic")
        res = json.loads(self.cli("apple,j314c", env_tier="basic", xml=XML_BASIC, marker=True).stdout)
        self.assertEqual(res["tier"], "apple-services")
        # The XML reaches the script.
        res = json.loads(self.cli("apple,j314c", xml=XML_APPLE).stdout)
        self.assertEqual(res["defined_tier"], "apple-services")
        # Only a disk, no definition (after `omvm virt rm`): basic, as cmd_virt makes it.
        res = json.loads(self.cli("apple,j314c", env_tier="apple-services", disk=True).stdout)
        self.assertEqual(res["tier"], "basic")
        self.assertIsNone(res["defined_tier"])
        res = json.loads(self.cli("apple,j314c", gui_env="OMVM_TIER=apple-services\n", disk=True).stdout)
        self.assertEqual(res["tier"], "basic")

    def test_cli_reads_only_the_test_root_and_asks_the_stub_omvm(self):
        # No manifest under the test root: nothing enrolled, the stub omvm is never asked.
        r = self.cli("apple,j314c")
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertIs(res["enrolled"], False)
        self.assertFalse(any(res["checks"][k] for k in ("sep_conf", "template_json", "sep_sock", "uid1_dev",
                                                         "apple_qemu")), res["checks"])
        self.assertEqual(r.calls, [])
        # A readable manifest under the test root answers enrolment.
        r = self.cli("apple,j314c", manifest=(json.dumps({"vms": {"vm1": {}}}), 0o644))
        self.assertIs(json.loads(r.stdout)["enrolled"], True)
        self.assertEqual(r.calls, [])
        # An unparsable manifest goes to `omvm helpers status vm1`: the stub, not the real omvm.
        r = self.cli("apple,j314c", manifest=("not json", 0o644),
                     helpers='echo "omvm helpers: VM is not configured for Linux helpers" >&2; exit 1')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIs(json.loads(r.stdout)["enrolled"], False)
        self.assertEqual(r.calls, ["omvm helpers status vm1"])

    @unittest.skipIf(os.geteuid() == 0, "root reads a mode-000 file")
    def test_cli_root_only_manifest_asks_helpers_status(self):
        r = self.cli("apple,j314c", manifest=(json.dumps({"vms": {"vm1": {}}}), 0),
                     helpers="echo ready; exit 0")
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertIs(res["enrolled"], True)
        self.assertIs(res["checks"]["helpers_ready"], True)
        self.assertEqual(r.calls, ["omvm helpers status vm1"])
        r = self.cli("apple,j314c", manifest=("{}", 0), helpers='echo "sudo: a password is required" >&2; exit 1')
        res = json.loads(r.stdout)
        self.assertIsNone(res["enrolled"])
        self.assertIn("Enrolled ?", res["details"])

    def test_cli_off_j314c_is_unsupported(self):
        for board in ("apple,j313 apple,t8103", ""):
            with self.subTest(board=board):
                r = self.cli(board)
                self.assertEqual(r.returncode, 0, r.stderr)
                res = json.loads(r.stdout)
                self.assertEqual(res["action"], "unsupported")
                self.assertFalse(res["actionable"])

    def test_cli_errors(self):
        r = self.cli("apple,j314c", env_tier="bogus")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("invalid OMVM_TIER", r.stderr)
        self.assertEqual(r.stdout, "")
        for args in ((), ("status",), ("enable", "vm1"), ("status", "vm1", "extra"), ("status", "../x")):
            with self.subTest(args=args):
                r = self.cli("apple,j314c", args=args)
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(r.stdout, "")


if __name__ == "__main__":
    unittest.main()
