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
    """README "Kernel", its sh blocks run as written in a temp HOME: the build
    runs only in a fresh clone at the pin, of the known release, when every
    substitution matched (an unmatched source line would build an unpatched
    kernel under the vmapple name); pacman gets only the package just built;
    the m1n1 pin backs up once and adds one block; and the docs match what
    omvm checks."""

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

    PKG = "linux-aurora-vmapple-7.2.11.aurora16vmapple-1-aarch64.pkg.tar.zst"

    def block(self, first_line):
        """The README sh block that starts with first_line, run as written."""
        readme = (ROOT / "README.md").read_text()
        start = readme.index(first_line)
        return readme[start:readme.index("\n```", start)] + "\n"

    def stub_bin(self, base, makepkg_rc=0):
        """makepkg -s leaves the package, its .sig, a -debug package and BUILT
        (and exits makepkg_rc); --packagelist names both packages as makepkg
        does. sudo appends its command to INSTALLED. A non-GNU sed gets -i ''."""
        b = base / "bin"
        stubs = {
            "makepkg": textwrap.dedent(f"""\
                if [ "$1" = --packagelist ]; then
                  echo "$PWD/{self.PKG}"; echo "$PWD/{self.PKG.replace('vmapple-7', 'vmapple-debug-7')}"; exit 0
                fi
                touch "$TESTROOT/BUILT" "{self.PKG}" "{self.PKG}.sig" "{self.PKG.replace('vmapple-7', 'vmapple-debug-7')}"
                exit {makepkg_rc}"""),
            "sudo": 'echo "$*" >> "$TESTROOT/INSTALLED"',
        }
        if subprocess.run(["sed", "--version"], capture_output=True).returncode != 0:
            stubs["sed"] = 'if [ "$1" = -i ]; then shift; exec /usr/bin/sed -i "" "$@"; fi\nexec /usr/bin/sed "$@"'
        for name, body in stubs.items():
            write_executable(b / name, f"#!/bin/sh\n{body}\n")
        return b

    def upstream(self, base, pkgbuild, pin=True):
        """A synthetic omarchy-pkgs: one commit with the PKGBUILD, tagged with
        the recipe's pin when pin is set (the README's clone URL is redirected
        here)."""
        repo = base / "upstream" / "omarchy-pkgs"
        (repo / "pkgbuilds" / "linux-aurora").mkdir(parents=True)
        (repo / "pkgbuilds" / "linux-aurora" / "PKGBUILD").write_text(pkgbuild)
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(git[:3] + ["init", "-q"], check=True)
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-qm", "synthetic"], check=True)
        if pin:
            subprocess.run(git + ["tag", "0d01c62212"], check=True)

    def run_recipe(self, pkgbuild=None, runs=1, makepkg_rc=0, pin=True, setup=None):
        """Run README's whole build block (clone to boot check) in a temp HOME
        with makepkg and sudo stubbed. pkgbuild=None leaves the upstream
        unreachable. Returns the last result, whether makepkg built, the
        clone's PKGBUILD and the sudo log."""
        if shutil.which("git") is None:
            self.skipTest("needs git")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / "home"
            home.mkdir()
            if pkgbuild is not None:
                self.upstream(base, pkgbuild, pin)
            if setup:
                setup(home)
            env = dict(PATH=f"{self.stub_bin(base, makepkg_rc)}:/usr/bin:/bin", HOME=str(home),
                       TESTROOT=str(base), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.{base}/upstream/.insteadOf",
                       GIT_CONFIG_VALUE_0="https://github.com/omacom/")
            script = self.block("git clone https://github.com/omacom/omarchy-pkgs")
            for _ in range(runs):
                r = subprocess.run(["bash", "-c", script], cwd=home, env=env,
                                   capture_output=True, text=True, timeout=60)
            tree = home / "omarchy-pkgs-vmapple" / "pkgbuilds" / "linux-aurora" / "PKGBUILD"
            installed = (base / "INSTALLED").read_text() if (base / "INSTALLED").exists() else ""
            return r, (base / "BUILT").exists(), tree.read_text() if tree.exists() else "", installed

    def test_matching_pkgbuild_builds_and_installs_only_the_built_package(self):
        r, built, out, installed = self.run_recipe(self.PKGBUILD)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(built, r.stderr)
        self.assertIn("sapoepsilon/linux-aurora.git#commit=5cff73a46900a12ede1cea4404da899f21846963", out)
        self.assertIn("pkgbase=linux-aurora-vmapple\n", out)
        lines = installed.splitlines()
        self.assertEqual(len(lines), 2, installed)
        # The kernel package by its full path: not its .sig, the -debug package
        # or anything else a glob would pick up.
        self.assertRegex(lines[0], r"^pacman -U /\S+/omarchy-pkgs-vmapple/pkgbuilds/linux-aurora/"
                         + self.PKG.replace(".", r"\.") + "$")
        self.assertEqual(lines[1], "omarchy-apple-silicon-boot-check")

    def test_failed_build_installs_nothing(self):
        r, built, _, installed = self.run_recipe(self.PKGBUILD, makepkg_rc=1)
        self.assertTrue(built, r.stderr)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(installed, "", "pacman -U ran after makepkg failed")

    def stale_tree(self, home, dirname):
        """A tree from an earlier or other recipe: edited PKGBUILD, old package."""
        d = home / dirname / "pkgbuilds" / "linux-aurora"
        d.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(home / dirname)], check=True)
        (d / "PKGBUILD").write_text(self.PKGBUILD.replace("_aurorarel=16", "_aurorarel=16vmapple")
                                    .replace("pkgbase=linux-aurora\n", "pkgbase=linux-aurora-vmapple\n"))
        (d / self.PKG.replace("7.2.11", "7.2.10")).write_text("old")

    def test_failed_clone_or_checkout_builds_and_installs_nothing(self):
        for label, kw in (
                ("upstream unreachable", dict(pkgbuild=None)),
                ("upstream unreachable, earlier tree left",
                 dict(pkgbuild=None, setup=lambda h: self.stale_tree(h, "omarchy-pkgs-vmapple"))),
                ("upstream unreachable, other omarchy-pkgs clone",
                 dict(pkgbuild=None, setup=lambda h: self.stale_tree(h, "omarchy-pkgs"))),
                ("pinned commit missing", dict(pkgbuild=self.PKGBUILD, pin=False)),
                ("earlier tree left, upstream fine",
                 dict(pkgbuild=self.PKGBUILD, setup=lambda h: self.stale_tree(h, "omarchy-pkgs-vmapple")))):
            with self.subTest(label):
                r, built, _, installed = self.run_recipe(**kw)
                self.assertNotEqual(r.returncode, 0)
                self.assertFalse(built, f"{label}: makepkg ran")
                self.assertEqual(installed, "", f"{label}: something was installed")

    def test_rerun_refuses_the_old_tree_and_leaves_it_alone(self):
        r, built, out, installed = self.run_recipe(self.PKGBUILD, runs=2)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("already exists", r.stderr)
        self.assertIn("_aurorarel=16vmapple\n", out)
        self.assertNotIn("vmapplevmapple", out)
        self.assertEqual(len(installed.splitlines()), 2, "the second run installed again")

    def test_pin_comes_before_the_install(self):
        readme = (ROOT / "README.md").read_text()
        self.assertLess(readme.index(self.block("f=/etc/default/update-m1n1\n")),
                        readme.index(self.block("git clone https://github.com/omacom/omarchy-pkgs")))

    def test_changed_pkgbuild_stops_before_makepkg(self):
        for label, old, new in (
                ("source line", "omacom/linux-aurora.git#commit=${_commit}", "omacom/linux-aurora.git#tag=v1"),
                ("pkgbase", "pkgbase=linux-aurora\n", "pkgbase='linux-aurora'\n"),
                ("conflicts", "  conflicts=(linux-asahi)\n", "  conflicts=(linux-asahi linux-foo)\n"),
                ("provides", "linux-asahi=${pkgver})", "linux-asahi=${pkgver} foo)"),
                ("mesa path", "\"$pkgdir/usr/lib/linux-aurora/extract", "\"${pkgdir}/usr/lib/linux-aurora/extract"),
                ("pkgname", 'pkgname=("$pkgbase" "$pkgbase-headers")', 'pkgname=("$pkgbase" "${pkgbase}-headers")'),
                ("another release", "_aurorarel=16\n", "_aurorarel=17\n"),
                ("already renamed", "_aurorarel=16\n", "_aurorarel=16vmapple\n")):
            with self.subTest(changed=label):
                r, built, _, installed = self.run_recipe(self.PKGBUILD.replace(old, new))
                self.assertFalse(built, f"{label}: makepkg ran on a PKGBUILD the sed did not fully edit")
                self.assertEqual(installed, "", f"{label}: pacman -U ran on a PKGBUILD the sed did not fully edit")

    def run_pin(self, original="ORIG=1\n", backup=None, runs=1):
        """README's m1n1 pin block run against a temp copy of
        /etc/default/update-m1n1 (sudo just runs the command)."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            write_executable(base / "bin" / "sudo", '#!/bin/sh\nexec "$@"\n')
            f = base / "update-m1n1"
            if original is not None:
                f.write_text(original)
            if backup is not None:
                (base / "update-m1n1.pre-omvm").write_text(backup)
            script = self.block("f=/etc/default/update-m1n1\n")
            self.assertEqual(script.count("/etc/default/update-m1n1"), 1)
            script = script.replace("/etc/default/update-m1n1", str(f))
            for _ in range(runs):
                r = subprocess.run(["bash", "-c", script], env={"PATH": f"{base / 'bin'}:/usr/bin:/bin"},
                                   capture_output=True, text=True, timeout=30)
            bak = base / "update-m1n1.pre-omvm"
            return r, f.read_text() if f.exists() else None, bak.read_text() if bak.exists() else None

    def test_pin_block_backs_up_once_and_adds_one_block(self):
        r, conf, bak = self.run_pin(runs=2)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(bak, "ORIG=1\n")
        self.assertTrue(conf.startswith("ORIG=1\n"))
        self.assertEqual(conf.count("# omvm:"), 1)
        self.assertEqual(conf.count("DTBS="), 1)

    def test_pin_block_stops_without_a_fresh_backup(self):
        r, conf, bak = self.run_pin(backup="OLDER=1\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual((conf, bak), ("ORIG=1\n", "OLDER=1\n"))
        r, conf, bak = self.run_pin(original=None)   # the backup fails
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual((conf, bak), (None, None))

    def test_docs_match_the_kvm_checks(self):
        readme = (ROOT / "README.md").read_text().replace("\n", " ")
        self.assertIn("predates the `kvm.apple_pauth` switch", readme)
        lic = (ROOT / "LICENSING.md").read_text().replace("\n", " ")
        self.assertNotIn("checks for the NISV one", lic)
        self.assertIn("checks both switches", lic)
        self.assertIn("stop here", readme)


if __name__ == "__main__":
    unittest.main()
