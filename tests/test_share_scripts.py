#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Small guards in share/ shell scripts, with stubbed tools:

- guest-login.sh: the managed Setup Assistant plist is chmod'ed only when it
  exists (a v2 guest can leave it unwritten), and the script still succeeds.
- bake-golden.sh / bake-xcode-dmg.sh run alone (no CPUS/RAM from omvm): the
  guest size comes from share/vm-size.py's host default, an explicit one is
  passed through.
"""
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
SHARE = ROOT / "share"


def write_executable(path: Path, body: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class GuestLoginPlistGuardTests(unittest.TestCase):
    def run_login(self, plist_exists):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            b = base / "bin"
            log = base / "calls.log"
            log.write_text("")
            stubs = {
                "sudo": '[ "$1" = -n ] && shift\nexec "$@"\n',
                "id": 'echo 501\n',
                "base64": 'cat >/dev/null\n',
                "tee": 'cat >/dev/null\n',
                "sw_vers": '[ "$1" = -productVersion ] && echo 26.4 || echo 25E246\n',
                "test": f'echo "test $*" >> "{log}"\n[ "${{PLIST_EXISTS:-0}}" = 1 ]\n',
            }
            for tool in ("chown", "chmod", "mkdir", "defaults"):
                stubs[tool] = f'echo "{tool} $*" >> "{log}"\n'
            for name, body in stubs.items():
                write_executable(b / name, "#!/bin/bash\n" + body)
            script = "LOGIN_USER=testuser\nKCPASSWORD_B64=AAAA\n" + (SHARE / "guest-login.sh").read_text()
            r = subprocess.run(["bash", "-s"], input=script, capture_output=True, text=True,
                               env={"PATH": f"{b}:/usr/bin:/bin", "HOME": td,
                                    "PLIST_EXISTS": "1" if plist_exists else "0"})
            return r, log.read_text()

    def test_missing_managed_plist_is_skipped(self):
        r, calls = self.run_login(plist_exists=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("automatic login: testuser", r.stdout)
        mp = "/Library/Managed Preferences"
        self.assertIn(f"test -e {mp}/com.apple.SetupAssistant.managed.plist", calls)
        self.assertIn(f"test -e {mp}/testuser/com.apple.SetupAssistant.managed.plist", calls)
        self.assertNotIn("chmod 644", calls)
        self.assertIn(f"defaults write {mp}/testuser/com.apple.SetupAssistant.managed SkipCloudSetup -bool true", calls)

    def test_existing_managed_plist_is_made_readable(self):
        r, calls = self.run_login(plist_exists=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        mp = "/Library/Managed Preferences"
        self.assertIn(f"chmod 644 {mp}/com.apple.SetupAssistant.managed.plist", calls)
        self.assertIn(f"chmod 644 {mp}/testuser/com.apple.SetupAssistant.managed.plist", calls)


class BakeSizeFallbackTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        base = self.base = Path(self._td.name)
        self.share = base / "share"
        self.share.mkdir()
        for s in ("bake-golden.sh", "bake-xcode-dmg.sh"):
            shutil.copy(SHARE / s, self.share / s)
        (self.share / "vm-size.py").write_text(textwrap.dedent("""\
            import sys
            if sys.argv[1:] != ["defaults"]:
                sys.exit(64)
            print(3, 5)
        """))
        self.repo = base / "repo"
        self.log = base / "vm-run.log"
        write_executable(self.repo / "scripts" / "vm-run.sh",
                         f'#!/usr/bin/env bash\necho "CPUS=$CPUS RAM=$RAM" >> "{self.log}"\nexit 1\n')
        self.src = base / "golden-v0"
        (self.src / "guest").mkdir(parents=True)
        self.xip = base / "Xcode.dmg"
        self.xip.write_bytes(b"dmg")

    def tearDown(self):
        self._td.cleanup()

    def run_bake(self, script, **size):
        self.log.write_text("")
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.base), "OMVM_REPO": str(self.repo),
               "RUNNER_KEY": str(self.base / "key"), "GUEST_USER": "testuser", **size}
        if script == "bake-golden.sh":
            args = [str(self.src), str(self.base / "golden-v1"), "note", "true"]
        else:
            args = [str(self.src), str(self.base / "golden-v2"), str(self.xip)]
        r = subprocess.run(["bash", str(self.share / script), *args], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        return self.log.read_text().splitlines()[0]

    def test_size_defaults_from_vm_size_when_run_alone(self):
        for script in ("bake-golden.sh", "bake-xcode-dmg.sh"):
            with self.subTest(script=script):
                self.assertEqual(self.run_bake(script), "CPUS=3 RAM=5G")
                self.assertEqual(self.run_bake(script, CPUS="2"), "CPUS=2 RAM=5G")
                self.assertEqual(self.run_bake(script, RAM="6144M"), "CPUS=3 RAM=6144M")
                self.assertEqual(self.run_bake(script, CPUS="4", RAM="8G"), "CPUS=4 RAM=8G")

    def test_a_failing_vm_size_stops_with_a_message(self):
        for body in ("import sys\nsys.exit(1)\n", "pass\n", "print('x y')\n"):
            (self.share / "vm-size.py").write_text(body)
            for script in ("bake-golden.sh", "bake-xcode-dmg.sh"):
                with self.subTest(script=script, body=body):
                    self.log.write_text("")
                    env = {"PATH": "/usr/bin:/bin", "HOME": str(self.base), "OMVM_REPO": str(self.repo),
                           "RUNNER_KEY": str(self.base / "key"), "GUEST_USER": "testuser"}
                    if script == "bake-golden.sh":
                        args = [str(self.src), str(self.base / "golden-v1"), "note", "true"]
                    else:
                        args = [str(self.src), str(self.base / "golden-v2"), str(self.xip)]
                    r = subprocess.run(["bash", str(self.share / script), *args], env=env,
                                       capture_output=True, text=True, timeout=60)
                    self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                    self.assertIn(f"{script}: no default guest size from vm-size.py", r.stderr)
                    self.assertIn("set CPUS and RAM", r.stderr)
                    self.assertEqual(self.log.read_text(), "")


class RunOnMacosKernelHintTests(unittest.TestCase):
    """share/run-on-macos.sh's last words: the reboot lands on Limine's default,
    which is stock linux-aurora (no macOS-guest KVM patches) unless BOOT_ORDER
    was changed, so it names the patched kernel README "Kernel" builds."""

    def test_hint_names_the_patched_kernel_the_readme_documents(self):
        script = (SHARE / "run-on-macos.sh").read_text()
        tail = script[script.index("ALL DONE."):]
        self.assertIn("KVM_CAP_ARM_NISV_LDST and KVM_CAP_ARM_APPLE_PAUTH", tail)
        self.assertNotIn("linux-aurora-vmapple", tail)
        self.assertIn("omvm ingest && omvm setup --xcode", tail)
        readme = (ROOT / "README.md").read_text()
        self.assertIn("`KVM_CAP_ARM_NISV_LDST` (`0x1000`)", readme)




class ReadmeKernelTests(unittest.TestCase):
    def test_docs_match_the_kvm_checks(self):
        readme = (ROOT / "README.md").read_text().replace("\n", " ")
        self.assertIn("`KVM_CAP_ARM_NISV_LDST` (`0x1000`)", readme)
        self.assertIn("`KVM_CAP_ARM_APPLE_PAUTH` (`0x1001`)", readme)
        self.assertIn("Nothing goes on the kernel command line", readme)
        self.assertIn("`omvm kvm-params undo`", readme)
        self.assertNotIn("omvm kvm-params apply", readme)
        lic = (ROOT / "LICENSING.md").read_text().replace("\n", " ")
        self.assertIn("asks `/dev/kvm` for both capabilities", lic)
        self.assertNotIn("kvm.apple_pauth", lic)


if __name__ == "__main__":
    unittest.main()
