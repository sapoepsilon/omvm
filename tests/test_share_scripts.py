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
                # `sudo -n test -e PLIST` resolves test on PATH: the guest's file system.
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
        # The keys are still written.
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
        # The scripts find vm-size.py beside their real path: copy them into a
        # share/ whose vm-size.py reports a fixed host default ("3 5").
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
        # vm-run.sh records the size it was started with, then fails, which
        # ends either script right there (set -e).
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
        self.assertNotEqual(r.returncode, 0)   # the stub launcher fails on purpose
        return self.log.read_text().splitlines()[0]

    def test_size_defaults_from_vm_size_when_run_alone(self):
        for script in ("bake-golden.sh", "bake-xcode-dmg.sh"):
            with self.subTest(script=script):
                self.assertEqual(self.run_bake(script), "CPUS=3 RAM=5G")
                self.assertEqual(self.run_bake(script, CPUS="2"), "CPUS=2 RAM=5G")
                self.assertEqual(self.run_bake(script, RAM="6144M"), "CPUS=3 RAM=6144M")
                self.assertEqual(self.run_bake(script, CPUS="4", RAM="8G"), "CPUS=4 RAM=8G")

    def test_a_failing_vm_size_stops_with_a_message(self):
        # vm-size.py fails, or prints nothing: a clear error, and no guest starts.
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
        self.assertIn("linux-aurora-vmapple", tail)
        self.assertIn("omvm ingest && omvm setup --xcode", tail)
        readme = (ROOT / "README.md").read_text()
        self.assertIn("pick `linux-aurora-vmapple` in Limine", readme.replace("\n", " "))



class ReadmeKernelRecipeTests(unittest.TestCase):
    """README "Kernel": the PKGBUILD edit only builds when every substitution
    matched (an unmatched source line would build an unpatched kernel under
    the vmapple name), and the docs match what omvm checks."""

    # The lines the recipe edits, as omarchy-pkgs 0d01c62212's
    # pkgbuilds/linux-aurora/PKGBUILD has them (headers package included,
    # whose linux-asahi-headers lines must stay).
    PKGBUILD = textwrap.dedent("""\
        # Based on the asahi-alarm linux-asahi package by Jos Dehaes and Matthias Kurz.
        _aurorarel=16
        pkgbase=linux-aurora
        pkgname=("$pkgbase" "$pkgbase-headers")
        source=("linux::git+https://github.com/omacom/linux-aurora.git#commit=${_commit}")
        package_linux() {
          provides=(WIREGUARD-MODULE linux-asahi=${pkgver})
          conflicts=(linux-asahi)
          install -m755 x \\
            "$pkgdir/usr/lib/linux-aurora/extract-mesa-calibration"
        }
        package_linux-headers() {
          provides=(linux-asahi-headers=${pkgver})
          conflicts=(linux-asahi-headers)
        }
        """)

    def recipe(self):
        """The build block from the PKGBUILD edit through the install and boot
        check (the clone/checkout lines before it need the network)."""
        readme = (ROOT / "README.md").read_text()
        start = readme.index("cd pkgbuilds/linux-aurora\n") + len("cd pkgbuilds/linux-aurora\n")
        end = readme.index("\n```", start)
        return readme[start:end] + "\n"

    def run_recipe(self, pkgbuild, runs=1, makepkg_rc=0):
        """Run the recipe with makepkg and sudo stubbed: makepkg leaves BUILT
        (and exits makepkg_rc), sudo appends its command to INSTALLED."""
        if subprocess.run(["sed", "--version"], capture_output=True).returncode != 0:
            self.skipTest("the recipe is for GNU sed (sed -i without a suffix)")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "PKGBUILD").write_text(pkgbuild)
            stubs = base / "bin"
            stubs.mkdir()
            for name, body in (
                    ("makepkg", f"touch \"$(dirname \"$0\")/../BUILT\"\nexit {makepkg_rc}"),
                    ("sudo", "echo \"$*\" >> \"$(dirname \"$0\")/../INSTALLED\"")):
                (stubs / name).write_text(f"#!/bin/sh\n{body}\n")
                (stubs / name).chmod(0o755)
            env = dict(os.environ, PATH=f"{stubs}:{os.environ.get('PATH', '/usr/bin:/bin')}")
            for _ in range(runs):
                r = subprocess.run(["bash", "-c", self.recipe()], cwd=base, env=env, capture_output=True, text=True)
            installed = (base / "INSTALLED").read_text() if (base / "INSTALLED").exists() else ""
            return r, (base / "BUILT").exists(), (base / "PKGBUILD").read_text(), installed

    def test_matching_pkgbuild_builds_and_installs_the_patched_kernel(self):
        r, built, out, installed = self.run_recipe(self.PKGBUILD)
        self.assertTrue(built, r.stderr)
        self.assertIn("sapoepsilon/linux-aurora.git#commit=5cff73a46900a12ede1cea4404da899f21846963", out)
        self.assertIn("pkgbase=linux-aurora-vmapple\n", out)
        self.assertEqual(installed.splitlines(), [
            "pacman -U linux-aurora-vmapple-*.pkg.tar.*", "omarchy-apple-silicon-boot-check"])

    def test_failed_build_installs_nothing(self):
        r, built, _, installed = self.run_recipe(self.PKGBUILD, makepkg_rc=1)
        self.assertTrue(built, r.stderr)
        self.assertEqual(installed, "", "pacman -U ran after makepkg failed")

    def test_rerun_does_not_rename_the_release_twice(self):
        r, built, out, _ = self.run_recipe(self.PKGBUILD, runs=2)
        self.assertIn("_aurorarel=16vmapple\n", out)
        self.assertNotIn("vmapplevmapple", out)

    def test_pin_comes_before_the_install(self):
        readme = (ROOT / "README.md").read_text()
        self.assertLess(readme.index("sudo tee -a /etc/default/update-m1n1"),
                        readme.index("sudo pacman -U linux-aurora-vmapple-"))

    def test_changed_pkgbuild_stops_before_makepkg(self):
        for label, old, new in (
                ("source line", "omacom/linux-aurora.git#commit=${_commit}", "omacom/linux-aurora.git#tag=v1"),
                ("pkgbase", "pkgbase=linux-aurora\n", "pkgbase='linux-aurora'\n"),
                ("conflicts", "  conflicts=(linux-asahi)\n", "  conflicts=(linux-asahi linux-foo)\n"),
                ("provides", "linux-asahi=${pkgver})", "linux-asahi=${pkgver} foo)"),
                ("mesa path", "\"$pkgdir/usr/lib/linux-aurora/extract", "\"${pkgdir}/usr/lib/linux-aurora/extract"),
                ("pkgname", 'pkgname=("$pkgbase" "$pkgbase-headers")', 'pkgname=("$pkgbase" "${pkgbase}-headers")')):
            with self.subTest(changed=label):
                r, built, _, installed = self.run_recipe(self.PKGBUILD.replace(old, new))
                self.assertFalse(built, f"{label}: makepkg ran on a PKGBUILD the sed did not fully edit")
                self.assertEqual(installed, "", f"{label}: pacman -U ran on a PKGBUILD the sed did not fully edit")

    def test_docs_match_the_kvm_checks(self):
        readme = (ROOT / "README.md").read_text().replace("\n", " ")
        self.assertIn("predates the `kvm.apple_pauth` switch", readme)
        lic = (ROOT / "LICENSING.md").read_text().replace("\n", " ")
        self.assertNotIn("checks for the NISV one", lic)
        self.assertIn("checks both switches", lic)
        self.assertIn("stop here", readme)


if __name__ == "__main__":
    unittest.main()
