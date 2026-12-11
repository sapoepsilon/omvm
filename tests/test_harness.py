#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The offline harness itself (tests/omvm_harness.py).

- The wrapper's board_compatible / hw_supported overrides really replace
  bin/omvm's, so no answer depends on the host's device tree.
- A renamed command-dispatch line, or a missing root PATH reset, fails loudly.
- The root-only PATH reset is gone from the generated wrapper and library, so
  stubs stay in front when the suite runs as root.
- Privileged host tools resolve to failing stubs; the host's /usr/bin and /bin
  are not on PATH; temp paths with shell metacharacters do not break stubs.
- No root action reaches the host: `omvm __priv` and every __priv_* function
  refuse in the wrapper and the library, whoever runs the suite; if bash's
  function list lacks one, has an unknown one or a stub does not take, the
  guard stops the script before dispatch.
- The stub virsh changes domain state as libvirt would (start, shutdown,
  destroy, suspend, resume, undefine), so `omvm stop` ends at once; the stub
  systemctl keeps enabled and active units apart.
- TMPDIR is under the test directory; a missing host tool fails by name.
- bin/omvm's own hw_supported (matcher and NUL-reading branches) still works.
"""
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import omvm_harness as hz  # noqa: E402

PROBE = """\
case "${1:-}" in
__probe_hw) if hw_supported; then echo HW=yes; else echo HW=no; fi; echo "BOARD=$(board_compatible || true)"; exit 0 ;;
__probe_need_hw) need_hw; echo NEED_HW=ok; exit 0 ;;
esac
"""


class WrapperOverrideTests(unittest.TestCase):
    def probe(self, board, cmd="__probe_hw", kvm=(), **env_extra):
        with tempfile.TemporaryDirectory() as td:
            env = hz.OmvmEnv(Path(td), board=board)
            for name, value in kvm:
                env.set_kvm(name, value)
            hz.write_executable(env.bin / "omarchy-hw-match-device-tree",
                                f"#!/usr/bin/env bash\necho matcher >> {hz.q(env.log)}\nexit 0\n")
            wrapper = hz.omvm_wrapper(Path(td), hz.BOARD_OVERRIDE + PROBE)
            r = subprocess.run([str(wrapper), cmd], env=env.env(**env_extra),
                               capture_output=True, text=True, timeout=60)
            return r, env.calls()

    def test_supported_board_from_the_test_file(self):
        for board in (hz.J314C, hz.J413):
            r, calls = self.probe(board)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("HW=yes", r.stdout)
            self.assertIn("BOARD=" + board.replace(b"\0", b" ").decode(), r.stdout)
            self.assertNotIn("matcher", calls)

    def test_unsupported_or_missing_board_is_unsupported_whatever_the_host(self):
        for board in (b"acme,x86-box\0", None):
            r, calls = self.probe(board)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("HW=no", r.stdout)
            self.assertNotIn("matcher", calls)

    def test_need_hw_refusal_is_testable(self):
        r, _ = self.probe(b"acme,x86-box\0", "__probe_need_hw", OMVM_UNSUPPORTED_HW=None)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("needs an Apple Silicon Mac running Omarchy, M1 or M2 tested", r.stderr)
        r, _ = self.probe(b"acme,x86-box\0", "__probe_need_hw", OMVM_UNSUPPORTED_HW="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("not an M1/M2 Mac", r.stdout)
        r, _ = self.probe(hz.J314C, "__probe_need_hw", OMVM_UNSUPPORTED_HW=None)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("NEED_HW=ok", r.stdout)
        self.assertNotIn("not an M1/M2 Mac", r.stdout + r.stderr)

    def test_need_hw_on_an_untested_chip_follows_the_kernel(self):
        m3 = (("chip", "M3"), ("chip_tested", "0"))
        r, _ = self.probe(hz.J504, "__probe_need_hw", kvm=m3, OMVM_UNSUPPORTED_HW=None)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("NEED_HW=ok", r.stdout)
        self.assertIn("macOS VMs are untested on this Mac's chip (M3) and will most likely fail; continuing", r.stdout)
        r, _ = self.probe(hz.J504, "__probe_need_hw", kvm=m3 + (("apple_pauth", False),), OMVM_UNSUPPORTED_HW=None)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("this Mac's chip (M3) doesn't give VMs Apple's pointer-authentication registers", r.stderr)
        self.assertNotIn("NEED_HW=ok", r.stdout)
        r, _ = self.probe(hz.J504, "__probe_need_hw", kvm=(("nisv_ldst", None),), OMVM_UNSUPPORTED_HW=None)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("cannot ask /dev/kvm", r.stderr)

    def test_overrides_sit_after_the_originals_and_before_dispatch(self):
        with tempfile.TemporaryDirectory() as td:
            text = hz.omvm_wrapper(Path(td)).read_text()
        dispatch = text.index(hz.DISPATCH)
        for fn in ("board_compatible() {", "hw_supported() {"):
            self.assertLess(text.index(fn), text.rindex(fn), fn)
            self.assertLess(text.rindex(fn), dispatch, fn)


class LoudFailureTests(unittest.TestCase):
    def fake_omvm(self, td, old, new):
        p = Path(td) / "omvm"
        src = hz.OMVM.read_text()
        self.assertIn(old, src)
        p.write_text(src.replace(old, new))
        return p

    def test_renamed_dispatch_marker_raises(self):
        with tempfile.TemporaryDirectory() as td:
            fake = self.fake_omvm(td, hz.DISPATCH, '\ncase "${1:-usage}" in\n')
            with mock.patch.object(hz, "OMVM", fake):
                with self.assertRaisesRegex(RuntimeError, "command dispatch"):
                    hz.omvm_lib(Path(td))
                with self.assertRaisesRegex(RuntimeError, "command dispatch"):
                    hz.omvm_wrapper(Path(td))
            self.assertFalse((Path(td) / "omvm-under-test").exists())

    def test_missing_root_path_reset_raises(self):
        with tempfile.TemporaryDirectory() as td:
            fake = self.fake_omvm(td, "if ((EUID == 0)); then", "if ((EUID == 4242)); then")
            with mock.patch.object(hz, "OMVM", fake):
                with self.assertRaisesRegex(RuntimeError, "root PATH reset"):
                    hz.omvm_lib(Path(td))
                with self.assertRaisesRegex(RuntimeError, "root PATH reset"):
                    hz.omvm_wrapper(Path(td))


class RootPathResetTests(unittest.TestCase):
    RESET = "export PATH=/usr/bin:/usr/sbin:/bin:/sbin"

    def test_reset_is_in_bin_omvm_but_not_in_generated_text(self):
        self.assertIn(self.RESET, hz.OMVM.read_text())
        with tempfile.TemporaryDirectory() as td:
            for text in (hz.omvm_lib(Path(td)).read_text(), hz.omvm_wrapper(Path(td)).read_text()):
                self.assertNotIn(self.RESET, text)
                self.assertNotRegex(text, r"(?m)^\s*(export\s+)?PATH=")
                self.assertIn("root PATH reset removed", text)
                self.assertIn("export LC_ALL=C.UTF-8", text)

    def test_generated_text_is_valid_bash(self):
        with tempfile.TemporaryDirectory() as td:
            for path in (hz.omvm_lib(Path(td)), hz.omvm_wrapper(Path(td))):
                r = subprocess.run([hz.HOST["bash"], "-n", str(path)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)


class StubbedHostTests(unittest.TestCase):
    def test_privileged_tools_resolve_to_failing_stubs(self):
        with tempfile.TemporaryDirectory() as td:
            env = hz.OmvmEnv(Path(td))
            e = env.env()
            dirs = e["PATH"].split(os.pathsep)
            self.assertEqual(dirs, [str(env.bin), str(env.hostbin)])
            for host_dir in ("/usr/bin", "/bin", "/usr/sbin", "/sbin"):
                self.assertNotIn(host_dir, dirs)
            for tool in (*hz.DENIED_TOOLS, "virsh", "systemctl", "ssh", "ssh-keygen", "git", "cp"):
                r = subprocess.run([hz.HOST["bash"], "-c", f'command -v {tool}'], env=e,
                                   capture_output=True, text=True)
                self.assertEqual(r.stdout.strip(), str(env.bin / tool), tool)
            for tool in hz.DENIED_TOOLS:
                r = subprocess.run([tool, "-n", "true"], env=e, capture_output=True, text=True)
                self.assertNotEqual(r.returncode, 0, tool)
                self.assertIn(f"DENIED {tool} -n true", env.calls())

    def test_ssh_keygen_stub_writes_only_the_asked_key(self):
        with tempfile.TemporaryDirectory() as td:
            env = hz.OmvmEnv(Path(td))
            key = Path(td) / "key"
            r = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "omvm", "-f", str(key)],
                               env=env.env(), capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(key.is_file())
            self.assertTrue(Path(f"{key}.pub").read_text().startswith("ssh-ed25519 "))

    def test_temp_path_with_shell_metacharacters(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / 'we$(touch PWNED)ird `touch PWNED2` "dir"'
            base.mkdir()
            env = hz.OmvmEnv(base)
            e = env.env()
            xml = base / "dom.xml"
            xml.write_text("<domain><name>vm1</name></domain>")
            for cmd in (["ssh", "guest", "true"], ["systemctl", "--user", "start", "x.timer"],
                        ["virsh", "-c", "qemu:///session", "define", str(xml)]):
                r = subprocess.run(cmd, env=e, cwd=td, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("ssh guest true", env.calls())
            self.assertIn("systemctl --user start x.timer", env.calls())
            self.assertTrue(env.domain_path("vm1").is_file())
            r = subprocess.run([str(env.omvm), "help"], env=e, cwd=td, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse((Path(td) / "PWNED").exists())
            self.assertFalse((Path(td) / "PWNED2").exists())



class DefaultEnvTests(unittest.TestCase):
    def test_default_board_is_supported_but_not_j314c_and_the_hw_gate_is_on(self):
        with tempfile.TemporaryDirectory() as td:
            env = hz.OmvmEnv(Path(td))
            self.assertEqual(env.dt.read_bytes(), hz.DEFAULT_BOARD)
            self.assertNotIn(b"apple,j314c", hz.DEFAULT_BOARD)
            e = env.env()
            self.assertNotIn("OMVM_UNSUPPORTED_HW", e)
            self.assertEqual(e["TMPDIR"], str(env.tmp))
            self.assertTrue(e["OMVM_SYS_ICD"].startswith(td))
            for key in ("OMVM_PKG_QEMU", "OMVM_PKG_MESA", "OMVM_HELPERS_ROOT", "OMVM_APPLE_QEMU"):
                self.assertTrue(e[key].startswith(td), key)
                self.assertFalse(Path(e[key]).exists(), key)
        with tempfile.TemporaryDirectory() as td:
            self.assertFalse(hz.OmvmEnv(Path(td), board=None).dt.exists())

    def test_mktemp_stays_under_the_test_directory(self):
        with tempfile.TemporaryDirectory() as td:
            env = hz.OmvmEnv(Path(td))
            r = subprocess.run(["mktemp"], env=env.env(), capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(r.stdout.strip().startswith(str(env.tmp) + "/"), r.stdout)

    def test_a_missing_host_tool_is_a_stub_that_names_it(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(hz.HOST, {"jq": None}):
                self.assertIn("jq", hz.missing_host_tools())
                d = hz.host_tools_dir(Path(td) / "hostbin")
            r = subprocess.run([str(d / "jq"), "."], capture_output=True, text=True)
            self.assertEqual(r.returncode, 127)
            self.assertIn("host tool 'jq' is missing", r.stderr)


class PrivGuardTests(unittest.TestCase):
    """`omvm __priv` writes sysfs as root: the harness copies never run it."""

    def test_wrapper_refuses_priv_before_dispatch(self):
        with tempfile.TemporaryDirectory() as td:
            env = hz.OmvmEnv(Path(td))
            for args in (("__priv", "governors", "0=performance"), ("__priv", "usb_grant", "1-1")):
                with self.subTest(args=args):
                    r = env.run(*args)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn("omvm __priv is not available in tests", r.stderr)
                    self.assertNotIn("must run as root", r.stderr)

    def test_every_priv_function_refuses_in_wrapper_and_library(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            names = sorted(set(re.findall(r"(?m)^(__priv_[a-z_]+)\(\)", hz.OMVM.read_text())))
            self.assertIn("__priv_governors", names)
            calls = "".join(f'{n} x 2>&1 && echo "RAN {n}" || echo "REFUSED {n}"\n' for n in names)
            lib = hz.omvm_lib(base)
            r = subprocess.run([hz.HOST["bash"], "-c", f"source {hz.q(lib)}\n{calls}"],
                               env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": td,
                                    "OMVM_DATA": str(base / "data"), "OMVM_SHARE": str(hz.SHARE)},
                               capture_output=True, text=True, timeout=60)
            for n in names:
                self.assertIn(f"REFUSED {n}", r.stdout, r.stdout + r.stderr)
                self.assertNotIn(f"RAN {n}", r.stdout)
                self.assertIn(f"omvm test harness: {n} is not available in tests", r.stdout)
            text = hz.omvm_wrapper(base).read_text()
            self.assertLess(text.index(hz.PRIV_GUARD), text.index(hz.DISPATCH))
            self.assertLess(text.index(hz.PRIV_REFUSAL), text.index(hz.DISPATCH))

    def test_priv_actions_match_bin_omvm(self):
        names = set(re.findall(r"(?m)^(__priv_[a-z_]+)\(\)", hz.OMVM.read_text()))
        self.assertEqual(names, set(hz.PRIV_ACTIONS))


FAKE_OMVM = """\
#!/usr/bin/env bash
if ((EUID == 0)); then
    export PATH=/usr/bin:/bin
fi
__priv_governors() { echo REAL governors; }
__priv_usb_grant() { echo REAL usb_grant; }
__priv_usb_revoke() { echo REAL usb_revoke; }
@EXTRA@
case "${1:-help}" in
__priv) shift; "__priv_$@" ;;
call) shift; "$@" ;;
*) echo DISPATCHED ;;
esac
"""


class PrivGuardFailsClosedTests(unittest.TestCase):
    """The guard checks bash's own function list and its stubs; anything off
    stops the wrapper and the library before a command or a caller runs."""

    def generated(self, extra="", *, drop=()):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        base = Path(td.name)
        src = FAKE_OMVM.replace("@EXTRA@", extra)
        for name in drop:
            src = "\n".join(l for l in src.splitlines() if not l.startswith(name + "()")) + "\n"
        fake = base / "omvm"
        fake.write_text(src)
        with mock.patch.object(hz, "OMVM", fake):
            return hz.omvm_wrapper(base, prelude=""), hz.omvm_lib(base, prelude="")

    def run_both(self, wrapper, lib, *args):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        w = subprocess.run([hz.HOST["bash"], str(wrapper), *args], env=env,
                           capture_output=True, text=True, timeout=30)
        calls = "".join(f"{a} x; echo rc=$?\n" for a in args[1:])
        l = subprocess.run([hz.HOST["bash"], "-c", f"source {hz.q(lib)}\n{calls}echo SOURCED"], env=env,
                           capture_output=True, text=True, timeout=30)
        return w, l

    def assert_refused(self, why, extra="", drop=()):
        w, l = self.run_both(*self.generated(extra, drop=drop), "call", "__priv_governors")
        for r in (w, l):
            self.assertNotEqual(r.returncode, 0, r.stdout)
            self.assertIn(why, r.stderr)
            self.assertIn("privilege guard failed", r.stderr)
            for marker in ("REAL", "DISPATCHED", "SOURCED", "rc="):
                self.assertNotIn(marker, r.stdout)

    def test_normal_case_stubs_every_action(self):
        wrapper, lib = self.generated()
        for name in hz.PRIV_ACTIONS:
            with self.subTest(name=name):
                w, l = self.run_both(wrapper, lib, "call", name)
                self.assertNotEqual(w.returncode, 0)
                self.assertIn(f"omvm test harness: {name} is not available in tests", w.stderr)
                self.assertIn("rc=1", l.stdout)
                self.assertIn("SOURCED", l.stdout)
                self.assertIn(f"omvm test harness: {name} is not available in tests", l.stderr)
                self.assertNotIn("REAL", w.stdout + l.stdout)
        w, _ = self.run_both(wrapper, lib, "help")
        self.assertEqual((w.returncode, w.stdout), (0, "DISPATCHED\n"))
        w, _ = self.run_both(wrapper, lib, "__priv", "governors")
        self.assertNotEqual(w.returncode, 0)
        self.assertIn("omvm __priv is not available in tests", w.stderr)
        self.assertNotIn("REAL", w.stdout)

    def test_no_priv_functions_refuses(self):
        self.assert_refused("bin/omvm defines no __priv_governors", drop=hz.PRIV_ACTIONS)

    def test_missing_expected_action_refuses(self):
        self.assert_refused("bin/omvm defines no __priv_usb_revoke", drop=("__priv_usb_revoke",))

    def test_unexpected_action_refuses(self):
        self.assert_refused("unexpected __priv_reboot", "__priv_reboot() { echo REAL reboot; }")

    def test_failed_replacement_refuses(self):
        self.assert_refused("could not replace __priv_usb_grant", "readonly -f __priv_usb_grant")

    def test_failed_inventory_refuses(self):
        self.assert_refused("cannot list bash functions", "declare() { return 1; }")


class StubVirshTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.env = hz.OmvmEnv(Path(td.name))
        self.e = self.env.env()

    def virsh(self, *args):
        return subprocess.run(["virsh", "-q", "-c", "qemu:///session", *args], env=self.e,
                              capture_output=True, text=True, timeout=30)

    def test_lifecycle_changes_state_like_libvirt(self):
        xml = self.env.base / "vm1.xml"
        xml.write_text("<domain><name>vm1</name></domain>")
        self.assertNotEqual(self.virsh("domstate", "vm1").returncode, 0)
        self.assertEqual(self.virsh("define", str(xml)).returncode, 0)
        steps = [
            ("start", 0, "running"), ("start", 1, "running"),
            ("suspend", 0, "paused"), ("suspend", 1, "paused"),
            ("resume", 0, "running"), ("resume", 1, "running"),
            ("shutdown", 0, "shut off"), ("shutdown", 1, "shut off"), ("destroy", 1, "shut off"),
            ("start", 0, "running"), ("destroy", 0, "shut off"),
        ]
        for verb, rc, state in steps:
            with self.subTest(verb=verb, state=state):
                r = self.virsh(verb, "vm1")
                self.assertEqual(r.returncode != 0, rc == 1, r.stderr)
                self.assertEqual(self.virsh("domstate", "vm1").stdout.strip(), state)
                self.assertEqual(self.env.state("vm1"), state)
        self.assertEqual(self.virsh("autostart", "vm1").returncode, 0)
        self.assertIn("Autostart:      enable", self.virsh("dominfo", "vm1").stdout)
        for args, want in ((("--disable", "vm1"), "disable"), (("vm1",), "enable"),
                           (("vm1", "--disable"), "disable")):
            with self.subTest(autostart=args):
                self.assertEqual(self.virsh("autostart", *args).returncode, 0)
                self.assertIn(f"Autostart:      {want}", self.virsh("dominfo", "vm1").stdout)
        self.assertEqual(self.virsh("undefine", "vm1").returncode, 0)
        self.assertNotEqual(self.virsh("dominfo", "vm1").returncode, 0)
        self.assertNotEqual(self.virsh("dumpxml", "--inactive", "vm1").returncode, 0)
        self.assertFalse(self.env.domain_path("vm1").exists())
        self.assertNotEqual(self.virsh("start", "vm1").returncode, 0)

    def test_define_refuses_what_libvirt_refuses(self):
        for label, text in (("path name", "<domain><name>../../evil</name></domain>"),
                            ("no name", "<domain/>"), ("not xml", "<domain>")):
            with self.subTest(label):
                xml = self.env.base / "bad.xml"
                xml.write_text(text)
                r = self.virsh("define", str(xml))
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("error:", r.stderr)
                self.assertEqual(sorted(p.name for p in self.env.domains.iterdir()), [])
        self.assertFalse((self.env.base / "evil.xml").exists())

    def test_virt_hook_skips_the_helper_gate_without_installed_helpers(self):
        xml = "<domain><name>vm1</name><os><type machine='vmapple'/></os></domain>"
        for op in (("prepare", "begin"), ("started", "begin")):
            with self.subTest(op=op):
                r = subprocess.run([str(self.env.omvm), "virt-hook", "vm1", *op, "-"], input=xml,
                                   env=self.e, capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("DENIED sudo", self.env.calls())
        helper = Path(self.e["OMVM_HELPERS_ROOT"]) / "usr/local/libexec/omvm-apple-helpers"
        hz.write_executable(helper, "#!/bin/sh\nexit 0\n")
        r = subprocess.run([str(self.env.omvm), "virt-hook", "vm1", "prepare", "begin", "-"], input=xml,
                           env=self.e, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("DENIED sudo -n /usr/local/libexec/omvm-apple-helpers gate vm1 prepare begin", self.env.calls())

    def test_omvm_stop_and_pause_end_at_once(self):
        r = self.env.run("virt", "vm1", hz.BUNDLE, "--mode", "remote")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.env.run("start", "vm1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.env.state("vm1"), "running")
        self.assertIn("omvm-vm@vm1.timer", self.env.units("active"))
        r = self.env.run("pause", "vm1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.env.state("vm1"), "paused")
        r = self.env.run("stop", "vm1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.env.state("vm1"), "shut off")
        self.assertNotIn("omvm-vm@vm1.timer", self.env.units("active"))
        calls = self.env.calls()
        self.assertLess(calls.index("virsh resume vm1"), calls.index("virsh shutdown vm1"))
        r = self.env.run("virt", "rm", "--yes", "vm1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.env.domain_path("vm1").exists())
        self.assertTrue((self.env.vmdir("vm1") / "disk.img").exists())


class StubSystemctlTests(unittest.TestCase):
    def test_enabled_and_active_are_separate_and_user_goes_anywhere(self):
        with tempfile.TemporaryDirectory() as td:
            env = hz.OmvmEnv(Path(td))
            e = env.env()

            def sc(*args):
                return subprocess.run(["systemctl", *args], env=e, capture_output=True, text=True).returncode

            u = "omvm-vm@vm1.timer"
            self.assertEqual(sc("-q", "--user", "is-active", u), 1)
            self.assertEqual(sc("--user", "is-enabled", "-q", u), 1)
            self.assertEqual(sc("--user", "enable", "--now", u), 0)
            self.assertEqual(sc("--user", "is-enabled", "-q", u), 0)
            self.assertEqual(sc("-q", "--user", "is-active", u), 0)
            self.assertEqual(sc("--user", "stop", u), 0)
            self.assertEqual(sc("-q", "--user", "is-active", u), 1)
            self.assertEqual(sc("--user", "is-enabled", u), 0)
            self.assertEqual(sc("--user", "start", u), 0)
            self.assertEqual(sc("--user", "disable", u), 0)
            self.assertEqual(sc("--user", "is-enabled", u), 1)
            self.assertEqual(sc("--user", "is-active", u), 0)
            self.assertEqual(sc("--user", "disable", "--now", u), 0)
            self.assertEqual(sc("--user", "is-active", u), 1)
            self.assertEqual(env.units("active"), [])
            self.assertEqual(env.units("enabled"), [])


class RealHwSupportedTests(unittest.TestCase):
    """bin/omvm's own hw_supported (the harness replaces it everywhere else),
    with its device-tree paths pointed at a test file."""

    DT_PATHS = "/proc/device-tree/compatible /sys/firmware/devicetree/base/compatible"

    def run_real(self, board, matcher=None):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            dt = base / "compatible"
            if board is not None:
                dt.write_bytes(board)
            text = hz.omvm_lib(base, prelude="").read_text()
            self.assertIn(self.DT_PATHS, text)
            lib = base / "real_hw.sh"
            lib.write_text(text.replace(self.DT_PATHS, f"{dt} {base / 'none'}"))
            (base / "env").mkdir()
            env = hz.OmvmEnv(base / "env")
            if matcher is not None:
                hz.write_executable(env.bin / "omarchy-hw-match-device-tree",
                                    f'#!/usr/bin/env bash\necho "matcher $*" >> {hz.q(env.log)}\nexit {matcher}\n')
            else:
                (env.bin / "omarchy-hw-match-device-tree").unlink()
            r = subprocess.run([hz.HOST["bash"], "-c", f"source {hz.q(lib)}\nhw_supported && echo YES || echo NO"],
                               env=env.env(), capture_output=True, text=True, timeout=60)
            return r.stdout.strip(), env.calls()

    def test_nul_reader_branch(self):
        self.assertEqual(self.run_real(hz.J314C)[0], "YES")
        self.assertEqual(self.run_real(hz.J413)[0], "YES")
        self.assertEqual(self.run_real(b"APPLE,T8103\0")[0], "YES")
        self.assertEqual(self.run_real(b"acme,x86-box\0apple,t8103x\0")[0], "NO")
        self.assertEqual(self.run_real(None)[0], "NO")

    def test_matcher_branch_wins_when_present(self):
        out, calls = self.run_real(b"acme,x86-box\0", matcher=0)
        self.assertEqual(out, "YES")
        self.assertIn("matcher apple,t8103 apple,t6000", calls)
        out, _ = self.run_real(hz.J314C, matcher=1)
        self.assertEqual(out, "NO")


if __name__ == "__main__":
    unittest.main()
