#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""contrib/apple-services/upstream-source-changes.patch and scripts/extract-aux.py.

Hermetic (always run):
- the patch is well formed (hunk line counts, touched files, header);
- the hardware-model validator the patch embeds accepts a binary-plist
  descriptor and refuses everything else;
- extract-aux.py extracts exactly the flash region and refuses bad input.

With OMVM_UPSTREAM_GUEST_TREE pointing at a checkout of
aquarat/apple-macos-arm64-vm-guest at the recorded base commit, the patch is
also applied to a copy of that tree, the results are compared with
provenance.json, and the patched restore scripts are run against mocked macOS
tools (uname, macosvm, shasum, git, ...) for every hardware-model option.
Nothing is downloaded and no real restore runs. The patch carries only
context lines, so the upstream files cannot be rebuilt from it and these
script tests stay gated; when the variable is set, a missing tree or a
checkout at another commit is an error, not a skip. To run them:

    git clone https://github.com/aquarat/apple-macos-arm64-vm-guest.git "$T"
    git -C "$T" checkout --detach 2ec3cb8745e81c368276852b0a2a8688875e5325
    OMVM_UPSTREAM_GUEST_TREE="$T" python3 -m unittest tests.test_upstream_source_changes -v
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
APPLE = ROOT / "contrib" / "apple-services"
PATCH = APPLE / "upstream-source-changes.patch"
EXTRACT = APPLE / "scripts" / "extract-aux.py"
MANIFEST = APPLE / "provenance.json"

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
MAGIC = 0x271DAD97FEB3D5A5
FLASH_OFFSET = 0x4000
FLASH_SIZE = 0x2000000
HEADER_PREFIXES = ("diff --git ", "index ", "--- ", "+++ ", "old mode ", "new mode ",
                   "new file mode ", "deleted file mode ", "similarity index ",
                   "rename from ", "rename to ")
V1_B64 = ("YnBsaXN0MDDTAQIDBAUGXxAZRGF0YVJlcHJlc2VudGF0aW9uVmVyc2lvbl8QD1BsYXRmb3Jt"
          "VmVyc2lvbl8QEk1pbmltdW1TdXBwb3J0ZWRPUxABEAKjBwgIEA0QAAgPKz1SVFZaXAAAAAAA"
          "AAEBAAAAAAAAAAkAAAAAAAAAAAAAAAAAAABe")
# A caller descriptor that differs from the Tahoe default (version 2).
V2_B64 = base64.b64encode(plistlib.dumps({"DataRepresentationVersion": 2, "PlatformVersion": 2},
                                         fmt=plistlib.FMT_BINARY)).decode()


def patch_files(text=None):
    """{path: [hunk lines]} from the patch, checking every hunk's counts.

    Outside a hunk only git's file-header lines (before the first hunk) and
    "\\ No newline" markers are allowed, so a +/- line beyond a hunk's
    declared counts is an error instead of being skipped unchecked."""
    text = PATCH.read_text(encoding="utf-8") if text is None else text
    blocks = re.split(r"(?m)^(?=diff --git )", text)
    files = {}
    for block in blocks[1:]:
        lines = block.splitlines()
        path = re.match(r"diff --git a/(\S+) b/(\S+)$", lines[0]).group(2)
        body, i, in_header = [], 0, True
        while i < len(lines):
            m = HUNK.match(lines[i])
            if not m:
                line = lines[i]
                if not ((in_header and line.startswith(HEADER_PREFIXES)) or line.startswith("\\")):
                    raise AssertionError(f"{path}: line outside any hunk {line!r}")
                i += 1
                continue
            in_header = False
            old, new = int(m.group(2) or 1), int(m.group(4) or 1)
            i += 1
            seen_old = seen_new = 0
            while i < len(lines) and (seen_old < old or seen_new < new):
                tag = lines[i][:1]
                if tag in (" ", ""):
                    seen_old += 1
                    seen_new += 1
                elif tag == "-":
                    seen_old += 1
                elif tag == "+":
                    seen_new += 1
                elif tag != "\\":
                    raise AssertionError(f"{path}: bad hunk line {lines[i]!r}")
                body.append(lines[i])
                i += 1
            if (seen_old, seen_new) != (old, new):
                raise AssertionError(f"{path}: hunk counts {seen_old},{seen_new} != {old},{new}")
        files[path] = body
    return blocks[0], files


def validator_source():
    """The python3 -c program the patched macos-restore.sh runs on MACOSVM_HWMODEL_B64."""
    added = "\n".join(l[1:] for l in patch_files()[1]["images/host/macos-restore.sh"]
                      if l.startswith("+"))
    m = re.search(r"python3 -I -c '\n(.*?)\n' \|\|", added, re.S)
    assert m, "validator not found in the patch"
    return m.group(1)


def aux_image(path, version=2, size=None, kind=1, magic=MAGIC):
    """A sparse native auxiliary file with markers at both ends of the flash."""
    size = FLASH_OFFSET + FLASH_SIZE + (0x1000 if version == 2 else 0) if size is None else size
    with open(path, "wb") as f:
        f.write(struct.pack("<QQQ", magic, version, kind))
        f.truncate(size)
        if size >= FLASH_OFFSET + FLASH_SIZE:
            f.seek(FLASH_OFFSET)
            f.write(b"FLASHSTART")
            f.seek(FLASH_OFFSET + FLASH_SIZE - 8)
            f.write(b"FLASHEND")
            if size > FLASH_OFFSET + FLASH_SIZE:
                f.write(b"METADATA")


class PatchShapeTest(unittest.TestCase):
    def test_hunks_and_files(self):
        header, files = patch_files()
        self.assertEqual(list(files), ["docs/IMAGES.md", "docs/NOTES.md",
                                       "images/host/macos-restore.sh",
                                       "scripts/provision-on-macos.sh"])
        listed = [f["path"] for f in json.loads(MANIFEST.read_text(encoding="utf-8"))
                  ["modified_source_patch"]["files"]]
        self.assertEqual(listed, list(files))
        self.assertIn("MACOSVM_FACTORY_HWMODEL=1", header, "the header explains the default")
        for path, body in files.items():
            for line in body:
                with self.subTest(path=path, line=line):
                    if line.startswith("+"):
                        self.assertEqual(line, line.rstrip(), "trailing whitespace")
                        self.assertNotRegex(line, r"/Users/|/home/|@[a-z0-9-]+\.[a-z]{2,}")

    def test_defaults_and_preflights_in_added_lines(self):
        files = patch_files()[1]
        restore = "\n".join(files["images/host/macos-restore.sh"])
        provision = "\n".join(files["scripts/provision-on-macos.sh"])
        # The version-1 default is kept: the constant is set for Tahoe unless opted out.
        self.assertIn('+    restore_env+=("MACOSVM_HWMODEL_B64=$HWMODEL_V1_B64")', restore)
        # The added hint, not the removed comment that also names the error.
        self.assertRegex(restore, r'(?m)^\+ +echo "hint: if VZ reported \\"VZErrorDomain -9 ')
        self.assertIn("apple-vendor-cap=on", restore)
        for text in (restore, provision):
            self.assertIn('+command -v python3 >/dev/null 2>&1 || die', text)
            self.assertIn('+test -f "$repo_root/scripts/extract-aux.py" || die', text)

    def test_lines_beyond_hunk_counts_are_refused(self):
        good = ("hdr\ndiff --git a/f b/f\nindex 1..2 100644\n--- a/f\n+++ b/f\n"
                "@@ -1,2 +1,2 @@\n ctx\n-old\n+new\n")
        self.assertEqual(patch_files(good)[1], {"f": [" ctx", "-old", "+new"]})
        self.assertEqual(patch_files(good + "\\ No newline at end of file\n")[1]["f"],
                         [" ctx", "-old", "+new"])
        for extra in ("+/home/someone/leak \n", "-dropped\n", " ctx2\n", "+++ b/g\n"):
            with self.subTest(extra=extra):
                with self.assertRaisesRegex(AssertionError, "outside any hunk"):
                    patch_files(good + extra)
        with self.assertRaisesRegex(AssertionError, "outside any hunk"):
            patch_files(good.replace("--- a/f", "+sneaky\n--- a/f"))
        with self.assertRaisesRegex(AssertionError, "hunk counts"):
            patch_files(good.replace("+new\n", ""))

    def test_v1_constant_is_version_1(self):
        model = plistlib.loads(base64.b64decode(V1_B64))
        self.assertEqual(model["DataRepresentationVersion"], 1)
        self.assertIn(f'HWMODEL_V1_B64="{V1_B64}"', PATCH.read_text(encoding="utf-8"))


class ValidatorTest(unittest.TestCase):
    def check(self, value):
        return subprocess.run([sys.executable, "-I", "-c", validator_source()],
                              input=value, text=True, capture_output=True).returncode

    def test_accepts_descriptors(self):
        self.assertEqual(self.check(V1_B64), 0)
        self.assertEqual(self.check(V2_B64), 0)

    def test_refuses_garbage(self):
        bad = {
            "not base64": "not base64!!",
            "base64 non-plist": base64.b64encode(b"hello world").decode(),
            "plist array": base64.b64encode(plistlib.dumps([1], fmt=plistlib.FMT_BINARY)).decode(),
            "no version": base64.b64encode(plistlib.dumps({"PlatformVersion": 2},
                                                          fmt=plistlib.FMT_BINARY)).decode(),
            "string version": base64.b64encode(plistlib.dumps({"DataRepresentationVersion": "2"},
                                                              fmt=plistlib.FMT_BINARY)).decode(),
        }
        for name, value in bad.items():
            with self.subTest(name):
                self.assertNotEqual(self.check(value), 0)


class ExtractAuxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.src, self.dst = self.tmp / "aux.img", self.tmp / "aux.img.trimmed"

    def run_tool(self, *args):
        return subprocess.run([sys.executable, "-I", str(EXTRACT), *map(str, args)],
                              capture_output=True, text=True)

    def assert_extracted(self, version):
        r = self.run_tool(self.src, self.dst)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"native auxiliary version {version}", r.stdout)
        data = self.dst.read_bytes()
        self.assertEqual(len(data), FLASH_SIZE)
        self.assertTrue(data.startswith(b"FLASHSTART"))
        self.assertTrue(data.endswith(b"FLASHEND"))
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["aux.img", "aux.img.trimmed"])

    def test_version_1_exact_size(self):
        aux_image(self.src, version=1)
        self.assert_extracted(1)

    def test_version_2_ignores_trailing_metadata(self):
        aux_image(self.src, version=2)
        before = self.src.read_bytes()
        self.assert_extracted(2)
        self.assertEqual(self.src.read_bytes(), before, "the native file is not modified")

    def test_refusals_leave_no_output(self):
        cases = {
            "bad magic": dict(magic=0x1234),
            "bad version": dict(version=3, size=FLASH_OFFSET + FLASH_SIZE),
            "bad kind": dict(kind=2),
            "v1 with metadata": dict(version=1, size=FLASH_OFFSET + FLASH_SIZE + 1),
            "too short": dict(version=2, size=FLASH_OFFSET + FLASH_SIZE - 1),
            "truncated header": dict(size=16),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                aux_image(self.src, **kw)
                r = self.run_tool(self.src, self.dst)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertTrue(r.stderr.startswith("error: "), r.stderr)
                self.assertEqual([p.name for p in self.tmp.iterdir()], ["aux.img"])

    def test_refuses_symlink_directory_and_same_file(self):
        aux_image(self.src, version=1)
        link = self.tmp / "link.img"
        link.symlink_to(self.src)
        self.assertEqual(self.run_tool(link, self.dst).returncode, 1)
        self.assertEqual(self.run_tool(self.tmp, self.dst).returncode, 1)
        r = self.run_tool(self.src, self.src)
        self.assertEqual(r.returncode, 1)
        self.assertIn("different files", r.stderr)
        self.assertEqual(self.src.stat().st_size, FLASH_OFFSET + FLASH_SIZE)


MOCKS = {
    "uname": 'case "$1" in -s) echo Darwin;; -m) echo arm64;; *) echo Darwin;; esac\n',
    "sw_vers": 'echo "ProductVersion: 26.0"\n',
    "strings": 'echo mBoot-1.2.3\n',
    "curl": 'echo "mock curl must not be called" >&2; exit 99\n',
    # Pretend the IPSW is the pinned one; MANIFEST hashes are not checked here.
    "shasum": 'if [ "$2" = 1 ]; then echo "$MOCK_IPSW_SHA1  $3"; else for f in "${@:3}"; do echo "0  $f"; done; fi\n',
    "git": 'case " $* " in *" rev-parse "*) echo 0000000000000000000000000000000000000000;; esac\n',
    "macosvm": r'''
log="$MOCK_LOG"
if [ "${MACOSVM_HWMODEL_B64+set}" = set ]; then echo "hwmodel=$MACOSVM_HWMODEL_B64" >> "$log"
else echo "hwmodel=<unset>" >> "$log"; fi
[ "${MOCK_MACOSVM_RC:-0}" = 0 ] || { echo "mock-vz: restore failed" >&2; exit "$MOCK_MACOSVM_RC"; }
while [ $# -gt 1 ]; do
  case "$1" in
    --disk) : > "${2%%,*}"; shift;;
    --aux) python3 -I -c '
import struct, sys
with open(sys.argv[1], "wb") as f:
    f.write(struct.pack("<QQQ", 0x271DAD97FEB3D5A5, 2, 1)); f.truncate(0x4000 + 0x2000000 + 0x1000)
' "$2"; shift;;
  esac
  shift
done
echo '{}' > "$1"
''',
}


@unittest.skipUnless(os.environ.get("OMVM_UPSTREAM_GUEST_TREE"),
                     "set OMVM_UPSTREAM_GUEST_TREE to an upstream checkout at the base commit "
                     "(see this module's docstring or contrib/apple-services/README.md)")
class PatchedScriptsTest(unittest.TestCase):
    """The patched restore scripts against mocked macOS tools."""

    @classmethod
    def setUpClass(cls):
        tree = Path(os.environ["OMVM_UPSTREAM_GUEST_TREE"])
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        base = manifest["upstream"]["base_commit"]
        # The variable was set on purpose: a wrong tree fails instead of skipping.
        r = subprocess.run(["git", "-C", str(tree), "rev-parse", "HEAD"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise AssertionError(f"OMVM_UPSTREAM_GUEST_TREE={tree} is not a git checkout: {r.stderr}")
        head = r.stdout.strip()
        if head != base:
            raise AssertionError(f"OMVM_UPSTREAM_GUEST_TREE={tree} is at {head}, not {base}")
        cls.tmp = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.tmp)
        cls.repo = cls.tmp / "repo"
        files = [f["path"] for f in manifest["modified_source_patch"]["files"]]
        for rel in files:
            (cls.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(tree / rel, cls.repo / rel)
        subprocess.run(["git", "apply", str(PATCH)], cwd=cls.repo, check=True, capture_output=True)
        for f in manifest["modified_source_patch"]["files"]:
            got = hashlib.sha256((cls.repo / f["path"]).read_bytes()).hexdigest()
            if got != f["reconstructed_sha256"]:
                raise AssertionError(f"{f['path']}: {got}")
        shutil.copy2(EXTRACT, cls.repo / "scripts" / "extract-aux.py")
        # The only absolute path a mock cannot shadow: Apple's firmware.
        restore = cls.repo / "images/host/macos-restore.sh"
        cls.booter = cls.tmp / "AVPBooter.vmapple2.bin"
        cls.booter.write_bytes(b"booter")
        restore.write_text(restore.read_text(encoding="utf-8").replace(
            "booter=/System/Library/Frameworks/Virtualization.framework/Resources/AVPBooter.vmapple2.bin",
            f"booter={cls.booter}"), encoding="utf-8")

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(dir=self.tmp))
        self.bin = self.work / "mockbin"
        self.bin.mkdir()
        for name, body in MOCKS.items():
            path = self.bin / name
            path.write_text("#!/usr/bin/env bash\n" + body)
            path.chmod(0o755)
        mv = self.work / "src/macosvm/macosvm/macosvm"
        mv.parent.mkdir(parents=True)
        shutil.copy2(self.bin / "macosvm", mv)
        (self.work / "ipsw").mkdir()
        (self.work / "ipsw" / "UniversalMac_26.4_25E246_Restore.ipsw").write_bytes(b"ipsw")
        (self.work / "ipsw" / "UniversalMac_13.6_22G120_Restore.ipsw").write_bytes(b"ipsw")
        self.log = self.work / "macosvm.log"

    def restore(self, target="tahoe", ipsw_sha1=None, **env):
        if ipsw_sha1 is None:
            text = (self.repo / "images/host/macos-restore.sh").read_text(encoding="utf-8")
            ipsw_sha1 = re.search(target + r"\)\n(?:.*\n)*?\s+IPSW_SHA1=(\w+)", text).group(1)
        full = {k: v for k, v in os.environ.items()
                if not k.startswith("MACOSVM_") and k != "MOCK_MACOSVM_RC"}
        full.update(PATH=f"{self.bin}:{os.environ['PATH']}", MOCK_LOG=str(self.log),
                    MOCK_IPSW_SHA1=ipsw_sha1, **env)
        return subprocess.run(["bash", str(self.repo / "images/host/macos-restore.sh"), target,
                               str(self.work)], env=full, capture_output=True, text=True)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def bundle(self, target="tahoe"):
        return self.work / ("tahoe-26.4-25E246-restore" if target == "tahoe"
                            else "ventura-13.6-22G120-restore")

    def assert_restored(self, r, hwmodel, label, target="tahoe"):
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), [f"hwmodel={hwmodel}"])
        self.assertIn(f"hardware model: {label}", r.stdout)
        self.assertIn(f"hardware model: {label}", (self.bundle(target) / "README.txt").read_text())
        self.assertEqual((self.bundle(target) / "guest/aux.img.trimmed").stat().st_size, FLASH_SIZE)

    def test_tahoe_default_is_version_1(self):
        r = self.restore()
        self.assert_restored(r, V1_B64, "version-1 descriptor")
        self.assertNotIn("apple-vendor-cap", r.stderr)

    def test_empty_override_counts_as_unset(self):
        self.assert_restored(self.restore(MACOSVM_HWMODEL_B64=""), V1_B64, "version-1 descriptor")

    def test_empty_override_with_factory_is_unset(self):
        # An inherited empty value must not reach macosvm as MACOSVM_HWMODEL_B64="".
        r = self.restore(MACOSVM_HWMODEL_B64="", MACOSVM_FACTORY_HWMODEL="1")
        self.assert_restored(r, "<unset>", "restore-image factory descriptor")

    def test_factory_opt_in(self):
        r = self.restore(MACOSVM_FACTORY_HWMODEL="1")
        self.assert_restored(r, "<unset>", "restore-image factory descriptor")
        self.assertIn("apple-vendor-cap=on", r.stderr)

    def test_ventura_default_is_factory(self):
        self.assert_restored(self.restore("ventura"), "<unset>",
                             "restore-image factory descriptor", "ventura")

    def test_caller_override_passed_through(self):
        # V2_B64 differs from the Tahoe default, so ignoring the caller would show.
        self.assertNotEqual(V2_B64, V1_B64)
        r = self.restore(MACOSVM_HWMODEL_B64=V2_B64)
        self.assert_restored(r, V2_B64, "caller-supplied MACOSVM_HWMODEL_B64 descriptor")
        self.assertNotIn(V2_B64, r.stdout + r.stderr, "the value is never printed")

    def test_refused_before_restore(self):
        cases = {
            "invalid base64": dict(MACOSVM_HWMODEL_B64="not base64!!"),
            "not a plist": dict(MACOSVM_HWMODEL_B64=base64.b64encode(b"hello").decode()),
            "factory and override": dict(MACOSVM_FACTORY_HWMODEL="1", MACOSVM_HWMODEL_B64=V1_B64),
            "bad factory value": dict(MACOSVM_FACTORY_HWMODEL="yes"),
            "retired option": dict(MACOSVM_COMPAT_HWMODEL_V1="1"),
        }
        for name, env in cases.items():
            with self.subTest(name):
                r = self.restore(**env)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("error: ", r.stderr)
                rejected = env.get("MACOSVM_HWMODEL_B64")
                if rejected:
                    self.assertNotIn(rejected, r.stdout + r.stderr, "the value is never printed")
                self.assertEqual(self.calls(), [])
                self.assertFalse(self.bundle().exists())

    def assert_failure_hint(self, r, label):
        self.assertEqual(r.returncode, 1)
        self.assertIn("mock-vz: restore failed", r.stderr)
        # The script's own hint; the mock never prints "VZErrorDomain".
        self.assertIn('hint: if VZ reported "VZErrorDomain -9', r.stderr)
        self.assertIn(f"restore the {label}; rerun without MACOSVM_FACTORY_HWMODEL", r.stderr)
        self.assertIn("no fallback", r.stderr)

    def test_factory_failure_hints_and_does_not_fall_back(self):
        r = self.restore(MACOSVM_FACTORY_HWMODEL="1", MOCK_MACOSVM_RC="1")
        self.assertEqual(self.calls(), ["hwmodel=<unset>"])
        self.assert_failure_hint(r, "restore-image factory descriptor")

    def test_caller_descriptor_failure_hints_and_does_not_fall_back(self):
        r = self.restore(MACOSVM_HWMODEL_B64=V2_B64, MOCK_MACOSVM_RC="1")
        self.assertEqual(self.calls(), [f"hwmodel={V2_B64}"])
        self.assert_failure_hint(r, "caller-supplied MACOSVM_HWMODEL_B64 descriptor")
        self.assertNotIn(V2_B64, r.stdout + r.stderr, "the value is never printed")

    def test_default_failure_has_no_factory_hint(self):
        r = self.restore(MOCK_MACOSVM_RC="1")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.calls(), [f"hwmodel={V1_B64}"])
        self.assertIn("no fallback", r.stderr)
        self.assertNotIn("hint:", r.stderr)

    def test_existing_disk_refused(self):
        (self.bundle() / "guest").mkdir(parents=True)
        (self.bundle() / "guest/disk.img").write_bytes(b"")
        r = self.restore()
        self.assertEqual(r.returncode, 1)
        self.assertIn("exists", r.stderr)
        self.assertEqual(self.calls(), [])

    def test_missing_extractor_refused_before_restore(self):
        extractor = self.repo / "scripts" / "extract-aux.py"
        saved = self.work / "extract-aux.py"
        shutil.move(extractor, saved)
        try:
            r = self.restore()
            self.assertEqual(r.returncode, 1)
            self.assertIn("extract-aux.py is missing", r.stderr)
            ipsw = self.work / "ipsw" / "UniversalMac_26.4_25E246_Restore.ipsw"
            p = subprocess.run(
                ["bash", str(self.repo / "scripts/provision-on-macos.sh"), str(ipsw)],
                env=dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                         MOCK_LOG=str(self.log), GUEST_DIR=str(self.work / "g")),
                input="y\n", capture_output=True, text=True)
            self.assertEqual(p.returncode, 1)
            self.assertIn("extract-aux.py is missing", p.stderr)
            self.assertEqual(self.calls(), [])
        finally:
            shutil.move(saved, extractor)


if __name__ == "__main__":
    unittest.main()
