#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""bin/omac with stub virsh and omvm (OMVM_BIN), on a fake host:

- `omac init` copies the source's apple_vendor_cap (it describes the disk) and
  nothing it does not have; the display mode is left to `omvm virt`.
- OMAC_VM may never be 'local' or 'remote' (nor 'macos').
- `omac init` stops, leaving the source alone, when the source is not shut off
  or the target already exists, and keeps the clone (with a note) when
  `omvm virt` fails.
- min_free_gib: the VM's size from `LC_ALL=C virsh dominfo` (rounded up to a
  whole GiB), else the size `omvm virt` would give a new VM on this host
  (share/vm-size.py), never a fixed 16 GiB.

PATH holds only the stubs and an allowlist of ordinary host tools
(omvm_harness.host_tools_dir), not the host's /usr/bin and /bin.
"""
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import omvm_harness as hz  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
REAL_CP = shutil.which("cp")
SHARE = ROOT / "share"
KIB = 1024 * 1024


def write_executable(path: Path, body: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class OmacHarness:
    def __init__(self, base: Path, mem_kib=int(7.6 * KIB), ncpu=8):
        self.base = base
        self.images = base / "images"
        self.log = base / "calls.log"
        self.log.write_text("")
        self.dominfo = base / "dominfo.txt"   # what `virsh dominfo macapps` prints (C locale)
        self.src_state = base / "src-state"   # `virsh domstate macos27` (default: shut off)
        self.virt_fails = base / "omvm-virt-fails"
        self.hostbin = hz.host_tools_dir(base / "hostbin")
        # A copy of bin/omac beside a share/ whose vm-size.py reports a fake host.
        self.omac = base / "pkg" / "bin" / "omac"
        self.omac.parent.mkdir(parents=True)
        shutil.copy(ROOT / "bin" / "omac", self.omac)
        share = base / "pkg" / "share"
        share.mkdir()
        for f in SHARE.iterdir():
            if f.name != "vm-size.py":
                (share / f.name).symlink_to(f)
        meminfo = base / "meminfo"
        meminfo.write_text(f"MemTotal:       {mem_kib} kB\n")
        (share / "vm-size.py").write_text(textwrap.dedent(f"""\
            import runpy, sys
            sys.argv = [{str(SHARE / 'vm-size.py')!r}, *sys.argv[1:2], "--meminfo", {str(meminfo)!r},
                        "--cpus", "{ncpu}", *sys.argv[2:]]
            runpy.run_path(sys.argv[0], run_name="__main__")
        """))
        self.bin = base / "bin"
        write_executable(self.bin / "omvm", textwrap.dedent(f"""\
            #!/usr/bin/env bash
            echo "omvm $*" >> "{self.log}"
            [ "$1" = virt ] && [ -e "{self.virt_fails}" ] && {{ echo "error: virt failed (test)" >&2; exit 1; }}
            exit 0
        """))
        if REAL_CP is None:
            raise RuntimeError("test_omac: no cp on this host")
        write_executable(
            self.bin / "cp",
            "#!/usr/bin/env bash\nargs=()\nfor a in \"$@\"; do [ \"$a\" = --reflink=auto ] && continue; "
            f"args+=(\"$a\"); done\nexec {hz.q(REAL_CP)} \"${{args[@]}}\"\n")
        write_executable(self.bin / "virsh", textwrap.dedent(f"""\
            #!/usr/bin/env bash
            while [ $# -gt 0 ]; do case "$1" in -q) shift ;; -c) shift 2 ;; *) break ;; esac; done
            echo "virsh $* LC_ALL=${{LC_ALL:-}}" >> "{self.log}"
            case "$1" in
            domstate)
                [ "$2" = macos27 ] || exit 1
                if [ -f "{self.src_state}" ]; then cat "{self.src_state}"; else echo "shut off"; fi ;;
            dominfo)
                [ "$2" = macapps ] && [ -f "{self.dominfo}" ] || exit 1
                if [ "${{LC_ALL:-}}" = C ]; then cat "{self.dominfo}"
                else sed 's/^Max memory:/Mémoire max :/' "{self.dominfo}"; fi ;;
            *) exit 1 ;;
            esac
        """))

    def source_vm(self, vendor_cap):
        src = self.images / "vms" / "macos27"
        src.mkdir(parents=True)
        for f in ("disk.img", "aux.img.trimmed", "vm.json"):
            (src / f).write_bytes(b"x")
        (src / "guest_major").write_text("27\n")
        (src / "guest_user").write_text("testuser\n")
        (src / "identity-provider.json").write_text("{}")   # never copied
        (src / "serial").write_text("ZXXXXXXXXX\n")          # never copied
        if vendor_cap:
            (src / "apple_vendor_cap").touch()
        return src

    def env(self, **extra):
        env = {"PATH": f"{self.bin}:{self.hostbin}", "HOME": str(self.base),
               "XDG_CONFIG_HOME": str(self.base / "config"), "OMVM_IMAGES": str(self.images),
               "OMVM_UPSTREAM": str(self.base / "upstream"), "OMVM_KEY": str(self.base / "key"),
               "OMVM_BIN": str(self.bin / "omvm"), "LANG": "fr_FR.UTF-8"}
        env.update(extra)
        return env

    def run(self, *args, **env):
        return subprocess.run([hz.HOST["bash"] or "bash", str(self.omac), *args], env=self.env(**env),
                              capture_output=True, text=True, timeout=60)

    def min_free_gib(self, **env):
        lib = self.omac.parent / "omac_lib.sh"
        # The definitions without the command dispatch; a renamed dispatch line
        # fails here instead of sourcing (and running) the whole script.
        lib.write_text(hz.split_dispatch(self.omac.read_text())[0] + "\n")
        # As cmd_up calls it: need="$(min_free_gib)" under set -euo pipefail.
        return subprocess.run([hz.HOST["bash"] or "bash", "-c", f'source "{lib}"\nneed="$(min_free_gib)"\necho "$need"'],
                              env=self.env(**env),
                              capture_output=True, text=True, timeout=60)


class OmacInitTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.h = OmacHarness(Path(self._td.name))

    def tearDown(self):
        self._td.cleanup()

    def test_init_copies_apple_vendor_cap_from_a_source_that_has_it(self):
        self.h.source_vm(vendor_cap=True)
        r = self.h.run("init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        d = self.h.images / "vms" / "macapps"
        self.assertTrue((d / "apple_vendor_cap").exists())
        self.assertEqual(sorted(p.name for p in d.iterdir() if not p.name.startswith(".")),
                         ["agent-notes.log", "apple_vendor_cap", "aux.img.trimmed", "disk.img",
                          "guest_major", "guest_user", "ssh_port", "vm.json"])
        self.assertEqual((d / "guest_major").read_text(), "27\n")
        # omvm virt picks the display mode: no --mode unless --remote.
        self.assertIn("omvm virt macapps\n", self.h.log.read_text())

    def test_init_without_apple_vendor_cap_does_not_invent_one(self):
        self.h.source_vm(vendor_cap=False)
        r = self.h.run("init", "--remote")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        d = self.h.images / "vms" / "macapps"
        self.assertFalse((d / "apple_vendor_cap").exists())
        self.assertFalse((d / "serial").exists())
        self.assertFalse((d / "identity-provider.json").exists())
        self.assertIn("omvm virt macapps --mode remote\n", self.h.log.read_text())

    def test_init_refuses_a_source_that_is_not_shut_off(self):
        src = self.h.source_vm(vendor_cap=False)
        for st in ("running", "paused"):
            with self.subTest(state=st):
                self.h.src_state.write_text(st + "\n")
                r = self.h.run("init")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(f"macos27 is '{st}': it must be shut off to be cloned", r.stderr)
                self.assertFalse((self.h.images / "vms" / "macapps").exists())
                self.assertNotIn("omvm virt", self.h.log.read_text())
        self.assertEqual(sorted(p.name for p in src.iterdir()),
                         ["aux.img.trimmed", "disk.img", "guest_major", "guest_user",
                          "identity-provider.json", "serial", "vm.json"])

    def test_init_refuses_an_existing_target(self):
        self.h.source_vm(vendor_cap=False)
        d = self.h.images / "vms" / "macapps"
        d.mkdir(parents=True)
        (d / "mine.txt").write_text("keep\n")
        r = self.h.run("init")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"{d} already exists (omac init only builds a new VM)", r.stderr)
        self.assertEqual([p.name for p in d.iterdir()], ["mine.txt"])
        self.assertNotIn("omvm virt", self.h.log.read_text())

    def test_init_keeps_the_clone_when_omvm_virt_fails(self):
        self.h.source_vm(vendor_cap=True)
        self.h.virt_fails.touch()
        r = self.h.run("init")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        d = self.h.images / "vms" / "macapps"
        self.assertIn(f"omvm virt macapps failed; the files are in {d} (remove it to retry)", r.stderr)
        self.assertIn("omvm virt macapps\n", self.h.log.read_text())
        self.assertTrue((d / "disk.img").exists())
        self.assertTrue((d / "apple_vendor_cap").exists())
        notes = (d / "agent-notes.log").read_text()
        self.assertIn("omac init omvm virt macapps failed", notes)
        self.assertNotIn(" ok port=", notes)
        self.assertNotIn("autostart", self.h.log.read_text())

    def test_local_remote_and_macos_are_not_vm_names(self):
        self.h.source_vm(vendor_cap=False)
        for vm in ("local", "remote", "macos", "a/b", ".hidden"):
            with self.subTest(vm=vm):
                r = self.h.run("init", OMAC_VM=vm)
                self.assertEqual(r.returncode, 1)
                self.assertIn(f"OMAC_VM='{vm}' is not allowed", r.stderr)
                self.assertFalse((self.h.images / "vms" / vm).exists())
        cfg = self.h.base / "config" / "omvm" / "gui.env"
        cfg.parent.mkdir(parents=True)
        cfg.write_text("OMAC_VM=remote\n")
        r = self.h.run("status")
        self.assertEqual(r.returncode, 1)
        self.assertIn("OMAC_VM='remote' is not allowed", r.stderr)
        self.assertEqual(self.h.log.read_text(), "")


class OmacMinFreeTests(unittest.TestCase):
    def harness(self, td, **kw):
        return OmacHarness(Path(td), **kw)

    def test_size_from_virsh_dominfo_in_the_c_locale(self):
        with tempfile.TemporaryDirectory() as td:
            h = self.harness(td)
            # 8388609 KiB is just over 8 GiB: rounded up to 9, plus a quarter (3).
            for kib, want in ((8388608, "10"), (16777216, "20"), (4194304, "5"), (8388609, "12")):
                with self.subTest(kib=kib):
                    h.dominfo.write_text(f"Id:             -\nName:           macapps\nMax memory:     {kib} KiB\n"
                                         f"Used memory:    {kib} KiB\n")
                    r = h.min_free_gib()
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(r.stdout.strip(), want)
            self.assertIn("virsh dominfo macapps LC_ALL=C", h.log.read_text())

    def test_unknown_size_falls_back_to_this_hosts_default(self):
        for mem_kib, ncpu, want in ((int(7.6 * KIB), 8, "5"), (int(62.8 * KIB), 10, "20"),
                                    (int(15.4 * KIB), 8, "10")):
            with self.subTest(mem_kib=mem_kib), tempfile.TemporaryDirectory() as td:
                h = self.harness(td, mem_kib=mem_kib, ncpu=ncpu)
                # no dominfo at all (not defined), then one without Max memory
                r = h.min_free_gib()
                self.assertEqual((r.returncode, r.stdout.strip()), (0, want), r.stderr)
                h.dominfo.write_text("Name:           macapps\nState:          shut off\n")
                r = h.min_free_gib()
                self.assertEqual((r.returncode, r.stdout.strip()), (0, want), r.stderr)

    def test_no_size_at_all_stops(self):
        with tempfile.TemporaryDirectory() as td:
            h = self.harness(td)
            (h.omac.parent.parent / "share" / "vm-size.py").write_text("import sys\nsys.exit(1)\n")
            r = h.min_free_gib()
            self.assertEqual(r.returncode, 1)
            self.assertIn("can't work out macapps's memory size", r.stderr)


if __name__ == "__main__":
    unittest.main()
