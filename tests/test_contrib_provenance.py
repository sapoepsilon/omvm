#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Provenance manifests under contrib/apple-services match the files they name.

- Every sha256 recorded for a file in this repository is recomputed.
- Hashes of files the ipatool patches produce are recomputed offline: every
  file they record is created by the cumulative patch, so its bytes come from
  the patch itself, and the incremental patch is applied to them here.
- Hashes of files that live only in the upstream kernel/QEMU trees are checked
  for form and for agreement with each other where the chain fixes them (a
  file a later patch does not touch keeps its earlier hash); files the SEP
  export patch creates are rebuilt from the patch and hashed offline. With
  OMVM_LINUX_AURORA_TREE or OMVM_QEMU_RECONSTRUCTED_TREE set, the patches are
  applied to (copies of) those trees and the base, prerequisite and
  reconstruction hashes are checked against the results.
- The QEMU patches are inspected offline: hunk counts, GnuTLS gating of the
  identity device, and the AES patch's opt-in, consistent IV-context decoding.
- File lists, counts, commit ids and the claims the READMEs repeat match the
  manifests and the patches.

Each manifest gets its own TestCase subclass of ProvenanceTestCase.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
APPLE = ROOT / "contrib" / "apple-services"
PREREQ = APPLE / "prerequisites"
IDENTITY = APPLE / "patches" / "identity-20261110"
EXPORT = IDENTITY / "linux-sep-export"
FAIRPLAY = APPLE / "patches" / "standalone-fairplay"

HEX40 = re.compile(r"\b[0-9a-f]{40}\b")
HEX64 = re.compile(r"[0-9a-f]{64}")
DIFF_HEADER = re.compile(r"^diff --git [^/\s]+/(\S+) [^/\s]+/(\S+)$", re.M)
NEW_PATH = re.compile(r"^\+\+\+ [^/\s]+/(\S+)", re.M)
HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def touched(patch):
    """Paths a patch changes, in order, without duplicates.

    Uses `diff --git` headers, or `+++ b/` lines for plain unified diffs.
    """
    text = Path(patch).read_text(encoding="utf-8")
    found = [new for _, new in DIFF_HEADER.findall(text)] or NEW_PATH.findall(text)
    paths = []
    for new in found:
        if new not in paths:
            paths.append(new)
    return paths


def parse_patch(patch):
    """{path: (is_new_file, hunks)} for a git-style patch.

    Each hunk is (old_start, old_count, [(tag, line_bytes), ...]) with the
    line's own newline kept, so `\\ No newline at end of file` is exact.
    """
    files = {}
    blocks = re.split(rb"(?m)^(?=diff --git )", Path(patch).read_bytes())
    for block in blocks:
        if not block.startswith(b"diff --git "):
            continue
        lines = block.splitlines(keepends=True)
        path = DIFF_HEADER.match(lines[0].decode().rstrip("\n")).group(2)
        header = block.split(b"\n@@ ", 1)[0]
        is_new = b"\nnew file mode " in header
        hunks, i = [], 0
        while i < len(lines):
            m = HUNK.match(lines[i])
            if not m:
                i += 1
                continue
            old_start, old_count = int(m.group(1)), int(m.group(2) or 1)
            new_count = int(m.group(4) or 1)
            body, old_seen, new_seen = [], 0, 0
            i += 1
            while i < len(lines) and (old_seen < old_count or new_seen < new_count
                                      or lines[i].startswith(b"\\")):
                line = lines[i]
                if line.startswith(b"\\"):
                    tag, text = body[-1]
                    body[-1] = (tag, text.rstrip(b"\n"))
                else:
                    tag, text = line[:1], line[1:]
                    if tag == b"\n":
                        tag, text = b" ", b"\n"
                    old_seen += tag in (b" ", b"-")
                    new_seen += tag in (b" ", b"+")
                    body.append((tag, text))
                i += 1
            hunks.append((old_start, old_count, body))
        files[path] = (is_new, hunks)
    return files


def apply_hunks(old, hunks):
    """Apply parsed hunks to bytes exactly (no offset or fuzz)."""
    src = old.splitlines(keepends=True)
    out, pos = [], 0
    for old_start, old_count, body in hunks:
        start = old_start - 1 if old_count else old_start
        if start < pos:
            raise ValueError("overlapping hunks")
        out.extend(src[pos:start])
        pos = start
        for tag, text in body:
            if tag == b"+":
                out.append(text)
                continue
            if pos >= len(src) or src[pos] != text:
                raise ValueError(f"hunk at line {old_start} does not match")
            if tag == b" ":
                out.append(text)
            pos += 1
    out.extend(src[pos:])
    return b"".join(out)


def new_file_bytes(parsed, path):
    is_new, hunks = parsed[path]
    if not is_new:
        raise KeyError(f"{path} is not created by the patch")
    return apply_hunks(b"", hunks)


def manifest_commits(*datas):
    """Every 40-hex string anywhere in the given manifests."""
    found = set()
    for data in datas:
        found.update(HEX40.findall(json.dumps(data)))
    return found


def number_in(text, phrase):
    """The integer (digits or a small English word) right before `phrase`."""
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
             "seven": 7, "eight": 8, "nine": 9, "ten": 10}
    m = re.search(r"(\d+|[A-Za-z]+)\s+" + r"\s+".join(map(re.escape, phrase.split())), text)
    if not m:
        raise AssertionError(f"{phrase!r} not found")
    token = m.group(1)
    if token.isdigit():
        return int(token)
    if token.lower() not in words:
        raise AssertionError(f"{phrase!r} is preceded by {token!r}, not a number")
    return words[token.lower()]


def hunk_count_errors(patch):
    """Hunks whose header line counts do not match their bodies.

    A hunk body must end exactly where the next hunk, the next file, or the
    patch ends; parse_patch alone would swallow following lines instead.
    """
    errors = []
    lines = Path(patch).read_bytes().splitlines(keepends=True)
    i = 0
    while i < len(lines):
        m = HUNK.match(lines[i])
        if not m:
            i += 1
            continue
        old_left, new_left = int(m.group(2) or 1), int(m.group(4) or 1)
        start = i + 1
        i += 1
        while i < len(lines) and (old_left or new_left):
            tag = lines[i][:1]
            if tag in (b" ", b"\n"):
                old_left, new_left = old_left - 1, new_left - 1
            elif tag == b"-":
                old_left -= 1
            elif tag == b"+":
                new_left -= 1
            elif tag != b"\\":
                break
            i += 1
        while i < len(lines) and lines[i].startswith(b"\\"):
            i += 1
        ok = (old_left == 0 and new_left == 0 and
              (i == len(lines) or lines[i].startswith((b"@@ ", b"diff --git ", b"-- \n"))))
        if not ok:
            errors.append(f"{Path(patch).name}: hunk at line {start} ({m.group(0).decode()})")
    return errors


def git_available():
    try:
        subprocess.run(["git", "--version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return False
    return True


def git_checkout_root():
    """ROOT when it is the top of its own git checkout, else None."""
    if not git_available():
        return None
    top = subprocess.run(["git", "-C", ROOT, "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True)
    if top.returncode or Path(top.stdout.strip()).resolve() != ROOT:
        return None
    return ROOT


def git_index_modes(prefix):
    """{path: mode} from the git index for files under prefix, or None."""
    if git_checkout_root() is None:
        return None
    out = subprocess.run(["git", "-C", ROOT, "ls-files", "-s", "-z", "--", prefix],
                         capture_output=True, check=True).stdout
    modes = {}
    for record in out.split(b"\0"):
        if record:
            meta, path = record.split(b"\t", 1)
            modes[path.decode()] = meta.split()[0].decode()
    return modes


def walk_commit_fields(data, where=""):
    """(location, value) for every manifest field that names a commit."""
    if isinstance(data, dict):
        for key, value in data.items():
            here = f"{where}/{key}"
            if isinstance(value, str) and re.search(r"commit$|^qemu_revision$|_qmp_revision$", key):
                yield here, value
            yield from walk_commit_fields(value, here)
    elif isinstance(data, list):
        for n, value in enumerate(data):
            yield from walk_commit_fields(value, f"{where}[{n}]")


def index_blobs(patch):
    """{path: (old_abbrev, new_abbrev)} from a patch's `index` lines."""
    blobs, path = {}, None
    for line in Path(patch).read_text(encoding="utf-8").splitlines():
        m = DIFF_HEADER.match(line)
        if m:
            path = m.group(2)
            continue
        m = re.match(r"^index ([0-9a-f]+)\.\.([0-9a-f]+)", line)
        if m and path:
            blobs[path] = (m.group(1), m.group(2))
    return blobs


class ProvenanceTestCase(unittest.TestCase):
    """Shared helpers; subclasses set MANIFEST."""

    MANIFEST = None

    @classmethod
    def setUpClass(cls):
        if cls.MANIFEST is None:
            raise unittest.SkipTest("abstract base")
        cls.data = json.loads(Path(cls.MANIFEST).read_text(encoding="utf-8"))

    def assertHashOf(self, path, expected):
        path = Path(path)
        self.assertTrue(path.is_file(), f"{path} is missing")
        try:
            shown = path.resolve().relative_to(ROOT)
        except ValueError:
            shown = path
        self.assertEqual(sha256(path), expected, f"sha256 of {shown}")

    def assertHex64(self, value, what):
        self.assertRegex(value, HEX64, what)
        self.assertEqual(len(value), 64, what)

    def validation(self, check):
        found = [v for v in self.data["validation"] if v["check"] == check]
        self.assertEqual(len(found), 1, f"one {check} validation entry")
        return found[0]


class PatchHelperTest(unittest.TestCase):
    """The offline patch applier rejects what git apply would reject."""

    def test_apply_and_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            patch = Path(tmp) / "p.patch"
            patch.write_bytes(
                b"diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1,2 +1,2 @@\n a\n-b\n+c\n"
                b"\\ No newline at end of file\n")
            hunks = parse_patch(patch)["f"][1]
            self.assertEqual(apply_hunks(b"a\nb\n", hunks), b"a\nc")
            with self.assertRaises(ValueError):
                apply_hunks(b"a\nx\n", hunks)


def prereq_patch(data, name):
    found = [p for p in data["patches"] if p["path"] == name]
    if len(found) != 1:
        raise AssertionError(f"one {name} entry in prerequisites/provenance.json")
    return found[0]


def ioc(direction, size, number, magic=0xB1):
    return (direction << 30) | (size << 16) | (magic << 8) | number


class PrerequisitesProvenanceTest(ProvenanceTestCase):
    MANIFEST = PREREQ / "provenance.json"

    def readme(self):
        return (PREREQ / "README.md").read_text(encoding="utf-8")

    def qemu(self):
        return prereq_patch(self.data, "qemu-identity-prerequisites.patch")

    def export(self):
        return self.data["linux_sep_export"]

    def test_patch_hashes(self):
        self.assertTrue(self.data["patches"])
        for patch in self.data["patches"]:
            with self.subTest(patch=patch["path"]):
                self.assertHashOf(PREREQ / patch["path"], patch["sha256"])

    def test_patch_file_lists_match_the_patches(self):
        for patch in self.data["patches"]:
            with self.subTest(patch=patch["path"]):
                listed = [f["path"] for f in patch["files"]]
                self.assertEqual(len(listed), len(set(listed)), "duplicate entries")
                self.assertEqual(sorted(listed), sorted(touched(PREREQ / patch["path"])))
                for f in patch["files"]:
                    self.assertHex64(f["base_sha256"], f["path"])
                    self.assertHex64(f["prerequisite_sha256"], f["path"])
                    self.assertNotEqual(f["base_sha256"], f["prerequisite_sha256"], f["path"])

    def test_linux_prerequisite_patch_is_gone(self):
        """The 7.3 kernel base carries the SEP stack: no Linux prerequisite patch."""
        self.assertEqual([p["path"] for p in self.data["patches"]],
                         ["qemu-identity-prerequisites.patch"])
        self.assertFalse((PREREQ / "linux-sep-prerequisites.patch").exists())

    def test_linux_sep_export_record_matches_the_patch(self):
        """The export patch is one `git diff base_commit source_commit`: its hash,
        file list, created files and modes match the record."""
        export = self.export()
        patch = (PREREQ / export["path"]).resolve()
        self.assertEqual(patch, (EXPORT / "export-attestation.patch").resolve())
        self.assertHashOf(patch, export["sha256"])
        self.assertEqual(export["base_branch"], "integration/aurora-7.3")
        self.assertIs(export["base_commit_public"], True)
        for commit in (export["base_commit"], export["source_commit"]):
            self.assertRegex(commit, r"^[0-9a-f]{40}$")
        self.assertNotEqual(export["base_commit"], export["source_commit"])
        parsed = parse_patch(patch)
        listed = [f["path"] for f in export["files"]]
        self.assertEqual(len(listed), len(set(listed)), "duplicate entries")
        self.assertEqual(listed, touched(patch))
        self.assertEqual(len(listed), 7)
        text = patch.read_text(encoding="utf-8")
        for f in export["files"]:
            with self.subTest(path=f["path"]):
                self.assertHex64(f["sha256"], f["path"])
                is_new = parsed[f["path"]][0]
                self.assertEqual(f["base_sha256"] is None, is_new, "null base hash iff the patch creates the file")
                if is_new:
                    self.assertEqual(hashlib.sha256(new_file_bytes(parsed, f["path"])).hexdigest(),
                                     f["sha256"])
                    self.assertIn(f"diff --git a/{f['path']} b/{f['path']}\nnew file mode {f['git_mode']}\n",
                                  text)
                else:
                    self.assertHex64(f["base_sha256"], f["path"])
                    self.assertNotEqual(f["base_sha256"], f["sha256"])
                    self.assertEqual(f["git_mode"], "100644")
        self.assertEqual({f["path"]: f["git_mode"] for f in export["files"]}[
            "tools/aurora-sep/aurora-sep-export-attestation"], "100755")
        self.assertEqual(hunk_count_errors(patch), [])

    def test_export_baseline_manifest_is_the_base_kernel(self):
        """The baseline names exactly the files the export patch modifies (not
        the ones it creates), with the 7.3 base's bytes recorded for them. The
        digests themselves are checked against a kernel tree by
        test_linux_base_hashes_and_application (OMVM_LINUX_AURORA_TREE)."""
        baseline = json.loads((EXPORT / "baseline-sha256.json").read_text(encoding="utf-8"))
        modified = [p for p, (is_new, _) in parse_patch(EXPORT / "export-attestation.patch").items()
                    if not is_new]
        self.assertEqual(sorted(baseline), sorted(modified))
        self.assertEqual(len(baseline), 5)
        base = {f["path"]: f["base_sha256"] for f in self.export()["files"]}
        for path, digest in baseline.items():
            with self.subTest(path=path):
                self.assertHex64(digest, path)
                self.assertEqual(digest, base[path])

    def test_linux_export_reconstruction_record(self):
        check = self.validation("linux_export_reconstruction")
        export = self.export()
        self.assertIs(check["passed"], True)
        self.assertIs(check["pre_export_baseline_manifest_matches"], True)
        self.assertEqual(check["source_commit"], export["source_commit"])
        self.assertNotIn("files", check, "result hashes live in linux_sep_export only")
        names = {v["check"] for v in self.data["validation"]}
        for gone in ("linux_prerequisite_then_export_reconstruction",
                     "kernel_aes_and_optional_irq_series_application", "rust_parser_only"):
            self.assertNotIn(gone, names)

    def test_export_ioctls_are_0x11_and_0x12_on_every_board(self):
        """The renumbered ioctls appear in the uapi header, the driver and the
        tool with the recorded sizes; nothing in the patch gates them on a board
        or carries the dropped attestation ACL parameter, and the READMEs say so."""
        parsed = parse_patch(EXPORT / "export-attestation.patch")

        def added(path):
            return "".join(text.decode() for _, _, body in parsed[path][1]
                           for tag, text in body if tag == b"+")

        uapi = added("include/uapi/linux/apple-sep.h")
        self.assertIn("#define SEP_BIO_EXPORT_ATTESTATION _IOR(SEP_BIO_IOC_MAGIC, 0x11, "
                      "struct sep_bio_export_attestation)", uapi)
        self.assertIn("#define SEP_BIO_SYSTEM_PUBLIC_KEY _IOWR(SEP_BIO_IOC_MAGIC, 0x12, "
                      "struct sep_bio_system_public_key)", uapi)
        bio = added("drivers/soc/apple/bio.rs")
        self.assertIn("IOC_EXPORT_ATTESTATION: u32 = _IOR::<ExportAttestation>(MAGIC, 0x11);", bio)
        self.assertIn("IOC_SYSTEM_PUBLIC_KEY: u32 = _IOWR::<SystemPublicKey>(MAGIC, 0x12);", bio)
        tool = added("tools/aurora-sep/aurora-sep-export-attestation")
        self.assertRegex(tool, r"EXPORT_ATTESTATION = \(2 << 30\) \| \(RESPONSE_SIZE << 16\) \| \(0xB1 << 8\) \| 0x11")
        self.assertRegex(tool, r"SYSTEM_PUBLIC_KEY = \(3 << 30\) \| \(SYSTEM_RESPONSE_SIZE << 16\) \| \(0xB1 << 8\) \| 0x12")
        self.assertEqual(ioc(2, 4176, 0x11), 0x9050B111)
        self.assertEqual(ioc(3, 4112, 0x12), 0xD010B112)
        everything = "".join(added(path) for path in parsed)
        for stale in ("EOPNOTSUPP", "refkey_attest_acl", "j314c", "J314C"):
            self.assertNotIn(stale, everything)
        self.assertIn(".ok_or(ENOKEY)", added("drivers/soc/apple/refkey.rs"))
        export_readme = " ".join((EXPORT / "README.md").read_text(encoding="utf-8").split())
        self.assertIn("`0x9050b111`", export_readme)
        self.assertIn("`0xd010b112`", export_readme)
        caveats = " ".join(self.data["privacy_review"]["runtime_caveats"])
        overlay = json.loads((APPLE / "provenance.json").read_text(encoding="utf-8"))
        for where, text in (("prerequisites/README.md", self.readme()),
                            ("linux-sep-export/README.md", export_readme),
                            ("../README.md", (APPLE / "README.md").read_text(encoding="utf-8")),
                            ("runtime_caveats", caveats),
                            ("../provenance.json privacy_review.note", overlay["privacy_review"]["note"])):
            with self.subTest(where=where):
                flat = " ".join(text.split())
                self.assertNotIn("EOPNOTSUPP", flat)
                self.assertNotIn("refkey_attest_acl", flat)
                self.assertNotIn("0x9050b10c", flat.lower())
                self.assertNotIn("0xd010b10d", flat.lower())
                self.assertNotRegex(flat, r"J314c[- ]only|on J314c only|xart_guard=1")
                if where != "../provenance.json privacy_review.note":
                    self.assertIn("every Mac the SEP driver binds to", flat)
                    self.assertIn("ENOKEY", flat)
                    self.assertIn("unverified", flat)

    def test_kvm_support_is_per_vm_capabilities(self):
        """The README names the per-VM KVM capabilities, not boot parameters."""
        flat = " ".join(self.readme().split())
        self.assertIn("`KVM_CAP_ARM_NISV_LDST`, `0x1000`", flat)
        self.assertIn("`KVM_CAP_ARM_APPLE_PAUTH`, `0x1001`", flat)
        self.assertIn("`feat/kvm-nisv-emulation`", flat)
        self.assertIn("`feat/kvm-apple-pauth`", flat)
        for stale in ("kvm.emulate_nisv_ldst", "kvm.apple_pauth", "kvm-params"):
            self.assertNotIn(stale, flat)

    def test_qemu_reconstruction_hashes_follow_the_chain(self):
        """cfg-host-identity.patch changes only cfg.c; Kconfig and meson.build
        keep their prerequisite hashes."""
        check = self.validation("qemu_prerequisite_then_cfg_reconstruction")
        qemu = self.qemu()
        files = {f["path"]: f["sha256"] for f in check["files"]}
        self.assertEqual(sorted(files), sorted(f["path"] for f in qemu["files"]))
        cfg = set(touched(IDENTITY / "cfg-host-identity.patch"))
        self.assertEqual(cfg, {"hw/vmapple/cfg.c"})
        for f in qemu["files"]:
            with self.subTest(path=f["path"]):
                self.assertHex64(files[f["path"]], f["path"])
                if f["path"] in cfg:
                    self.assertNotEqual(files[f["path"]], f["prerequisite_sha256"])
                else:
                    self.assertEqual(files[f["path"]], f["prerequisite_sha256"])

    def test_qemu_base_is_the_public_commit_and_series(self):
        qemu = self.qemu()
        public = self.data["qemu_public_base"]
        self.assertEqual(qemu["repository"], public["repository"])
        self.assertEqual(qemu["base_commit"], public["base_commit"])
        self.assertEqual(qemu["local_integration_commit"], public["resulting_local_commit"])
        self.assertNotEqual(qemu["base_commit"], qemu["local_integration_commit"])
        for commit in (qemu["base_commit"], qemu["local_integration_commit"]):
            self.assertRegex(commit, r"^[0-9a-f]{40}$")

    def test_series_paths_exist(self):
        """Each patch list names the root its paths are relative to, and they exist there."""
        public = self.data["qemu_public_base"]
        self.assertEqual(public["patches_root"], "repository root")
        for rel in public["patches"]:
            with self.subTest(patch=rel):
                self.assertTrue((ROOT / rel).is_file(), rel)
        flat = " ".join(self.readme().split())
        self.assertIn("relative to the omvm repository root", flat)
        self.assertIn("paths below are relative to this directory", flat)

    def test_linux_source_commit_is_marked_unpublished(self):
        """a0e14f37 is not on the recorded repository: the manifest says so the
        way the QEMU entry does, and the README does not imply it can be fetched."""
        export = self.export()
        self.assertIs(export["source_commit_public"], False)
        self.assertIn("unpublished", export["source_kind"])
        self.assertIn("cannot be fetched", export["source_kind"])
        self.assertIn("not on the public repository", self.qemu()["base_kind"])
        flat = " ".join(self.readme().split())
        self.assertIn("That commit is local and unpublished", flat)
        self.assertIn("cannot be fetched from the recorded repository", flat)
        self.assertNotIn("hardware status is the kernel branch's own", flat)
        compile_ = self.validation("kernel_rust_compile")
        self.assertNotIn("whose own build is that branch's record", compile_["scope"])

    def test_checks_that_do_not_cover_the_published_bytes_say_so(self):
        """No Rust check covers the published export patch, and a check that
        never ran names no toolchain it ran with."""
        compile_ = self.validation("kernel_rust_compile")
        self.assertIs(compile_["performed"], False)
        self.assertIn("no Rust check covers the published bytes", compile_["limitation"])
        for check in self.data["validation"]:
            with self.subTest(check=check["check"]):
                if check.get("performed") is False:
                    self.assertIsNone(check["passed"])
                    self.assertNotIn("toolchain", check)
                if check.get("passed") and check.get("covers_published_bytes") is not False:
                    self.assertNotIn("prototype", check.get("limitation", ""))
        flat = " ".join(self.readme().split())
        self.assertNotIn("No full fresh QEMU configure", flat)
        self.assertIn("no Rust check covers the published bytes", flat)

    def test_qemu_public_base_touched_file_count(self):
        public = self.data["qemu_public_base"]
        paths = set()
        for rel in public["patches"]:
            paths.update(touched(ROOT / rel))
        self.assertEqual(len(paths), public["checked_touched_files"])

    def test_qemu_compiler_check_counts(self):
        """All seven published files pass -Werror; six did at packaging time."""
        files = self.validation("qemu_configured_compiler_syntax")["files"]
        self.assertEqual(len(files), 7)
        self.assertTrue(all(f["passed"] for f in files))
        self.assertEqual(sum(1 for f in files if f["warnings_as_errors"]), 7)
        packaging = [f.get("packaging_time_warnings_as_errors", f["warnings_as_errors"]) for f in files]
        self.assertEqual(sum(packaging), 6)
        for f in files:
            if f["warnings_as_errors"]:
                self.assertNotIn("preexisting_warnings", f, f["path"])

    def test_readme_counts_match_the_manifest(self):
        text = self.readme()
        files = self.validation("qemu_configured_compiler_syntax")["files"]
        self.assertEqual(number_in(text, "relevant source/tool files"),
                         len(self.export()["files"]))
        self.assertEqual(number_in(text, "touched files were checked"),
                         self.data["qemu_public_base"]["checked_touched_files"])
        self.assertEqual(number_in(text, "QEMU C files pass syntax checks"), len(files))
        self.assertEqual(number_in(text, "also passed `-Werror` at packaging time"),
                         sum(f.get("packaging_time_warnings_as_errors", f["warnings_as_errors"])
                             for f in files))

    def test_readme_commit_ids_match_the_manifest(self):
        text = self.readme()
        known = manifest_commits(self.data)
        for commit in HEX40.findall(text):
            self.assertIn(commit, known, f"README commit {commit} is not in the manifest")
        for commit in (self.export()["base_commit"], self.export()["source_commit"],
                       self.data["qemu_public_base"]["base_commit"],
                       self.data["qemu_public_base"]["resulting_local_commit"]):
            self.assertIn(commit, text)

    @unittest.skipUnless(os.environ.get("OMVM_LINUX_AURORA_TREE"),
                         "set OMVM_LINUX_AURORA_TREE to a linux-aurora clone containing the pinned base commit")
    def test_linux_base_hashes_and_application(self):
        """Apply the export patch to base_commit in a scratch index and check every
        recorded hash and mode. source_commit is unpublished (source_commit_public
        is false), so the comparison with it runs only when the supplied tree has
        it; otherwise the rest is checked and the test reports a skip.

        Nothing is written to the supplied tree: new blobs go to a scratch
        object directory that borrows the tree's objects as an alternate."""
        tree = Path(os.environ["OMVM_LINUX_AURORA_TREE"])
        export = self.export()
        commit, source = export["base_commit"], export["source_commit"]

        def has_commit(rev):
            return subprocess.run(["git", "-C", tree, "cat-file", "-e", f"{rev}^{{commit}}"],
                                  capture_output=True).returncode == 0

        if not has_commit(commit):
            self.skipTest(f"{tree} does not contain base_commit {commit}")
        has_source = has_commit(source)
        baseline = json.loads((EXPORT / "baseline-sha256.json").read_text(encoding="utf-8"))
        for f in export["files"]:
            with self.subTest(path=f["path"], stage="base"):
                exists = subprocess.run(["git", "-C", tree, "cat-file", "-e", f"{commit}:{f['path']}"],
                                        capture_output=True).returncode == 0
                self.assertEqual(exists, f["base_sha256"] is not None)
                if exists:
                    blob = subprocess.run(["git", "-C", tree, "show", f"{commit}:{f['path']}"],
                                          check=True, capture_output=True).stdout
                    self.assertEqual(hashlib.sha256(blob).hexdigest(), f["base_sha256"])
                    self.assertEqual(baseline[f["path"]], f["base_sha256"])
        objects = Path(subprocess.run(["git", "-C", tree, "rev-parse", "--git-path", "objects"],
                                      check=True, capture_output=True, text=True).stdout.strip())
        if not objects.is_absolute():
            objects = tree / objects
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp) / "objects"
            (scratch / "info").mkdir(parents=True)
            (scratch / "pack").mkdir()
            env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"),
                       GIT_OBJECT_DIRECTORY=str(scratch),
                       GIT_ALTERNATE_OBJECT_DIRECTORIES=str(objects.resolve()))
            subprocess.run(["git", "-C", tree, "read-tree", commit], check=True, env=env)
            subprocess.run(["git", "-C", tree, "apply", "--cached",
                            EXPORT / "export-attestation.patch"], check=True, env=env)
            for f in export["files"]:
                with self.subTest(path=f["path"], stage="export reconstruction"):
                    staged = subprocess.run(["git", "-C", tree, "show", f":{f['path']}"],
                                            check=True, capture_output=True, env=env).stdout
                    self.assertEqual(hashlib.sha256(staged).hexdigest(), f["sha256"])
                    mode = subprocess.run(["git", "-C", tree, "ls-files", "-s", "--", f["path"]],
                                          check=True, capture_output=True, text=True, env=env).stdout.split()[0]
                    self.assertEqual(mode, f["git_mode"])
                if not has_source:
                    continue
                with self.subTest(path=f["path"], stage="source commit"):
                    blob = subprocess.run(["git", "-C", tree, "show", f"{source}:{f['path']}"],
                                          check=True, capture_output=True, env=env).stdout
                    self.assertEqual(hashlib.sha256(blob).hexdigest(), f["sha256"])
                    want = subprocess.run(["git", "-C", tree, "ls-tree", source, "--", f["path"]],
                                          check=True, capture_output=True, text=True, env=env).stdout.split()[0]
                    self.assertEqual(f["git_mode"], want)
            if has_source:
                changed = subprocess.run(["git", "-C", tree, "diff", "--name-only", commit, source],
                                         check=True, capture_output=True, text=True, env=env).stdout.split()
                self.assertEqual(sorted(changed), sorted(f["path"] for f in export["files"]))
        if not has_source:
            self.skipTest(f"base and reconstruction hashes match; source_commit {source} "
                          f"is unpublished and not in {tree}, so the source-commit comparison did not run")

    @unittest.skipUnless(os.environ.get("OMVM_QEMU_RECONSTRUCTED_TREE"),
                         "set OMVM_QEMU_RECONSTRUCTED_TREE to a clean QEMU checkout with the public "
                         "series applied (see prerequisites/README.md)")
    def test_qemu_base_hashes_and_application(self):
        """Apply the published QEMU chain to copies of the tree's files and check
        every recorded hash: base, prerequisite, cfg reconstruction, and the
        AES/QMP patches' own index blobs."""
        tree = Path(os.environ["OMVM_QEMU_RECONSTRUCTED_TREE"])
        qemu = self.qemu()
        for f in qemu["files"]:
            with self.subTest(path=f["path"], stage="base"):
                self.assertHashOf(tree / f["path"], f["base_sha256"])
        later = [IDENTITY / "qemu-aes-command-context.patch",
                 IDENTITY / "virtio-qmp-backend-features.patch"]
        paths = {f["path"] for f in qemu["files"]}
        for patch in later:
            paths.update(touched(patch))
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            subprocess.run(["git", "init", "-q", work], check=True)
            for rel in paths:
                (work / rel).parent.mkdir(parents=True, exist_ok=True)
                (work / rel).write_bytes((tree / rel).read_bytes())

            def apply(patch):
                subprocess.run(["git", "-C", work, "apply", patch], check=True)

            for patch in later:
                for path, (old, _) in index_blobs(patch).items():
                    with self.subTest(path=path, stage="base blob"):
                        blob = subprocess.run(["git", "-C", work, "hash-object", path], check=True,
                                              capture_output=True, text=True).stdout.strip()
                        self.assertTrue(blob.startswith(old), f"{path}: {blob} is not {old}")
            apply(PREREQ / qemu["path"])
            for f in qemu["files"]:
                with self.subTest(path=f["path"], stage="prerequisite"):
                    self.assertHashOf(work / f["path"], f["prerequisite_sha256"])
            apply(IDENTITY / "cfg-host-identity.patch")
            for f in self.validation("qemu_prerequisite_then_cfg_reconstruction")["files"]:
                with self.subTest(path=f["path"], stage="cfg reconstruction"):
                    self.assertHashOf(work / f["path"], f["sha256"])
            for patch in later:
                apply(patch)
                for path, (_, new) in index_blobs(patch).items():
                    with self.subTest(path=path, stage=patch.name):
                        blob = subprocess.run(["git", "-C", work, "hash-object", path], check=True,
                                              capture_output=True, text=True).stdout.strip()
                        self.assertTrue(blob.startswith(new), f"{path}: {blob} is not {new}")

    def test_qemu_patch_hunk_counts(self):
        """Every hunk header in the published QEMU patches matches its body."""
        for patch in (PREREQ / "qemu-identity-prerequisites.patch",
                      IDENTITY / "cfg-host-identity.patch",
                      IDENTITY / "qemu-aes-command-context.patch",
                      IDENTITY / "virtio-qmp-backend-features.patch"):
            with self.subTest(patch=patch.name):
                self.assertTrue(touched(patch), "no file sections")
                self.assertEqual(hunk_count_errors(patch), [])

    def test_qemu_identity_needs_gnutls_and_fails_cleanly(self):
        """The README's GnuTLS claim matches the prerequisite and vmapple.c:
        the identity device builds only with GnuTLS, and identity=on is refused
        (not aborted) when it is missing; the mailbox and FairPlay devices have
        their own implied symbols."""
        parsed = parse_patch(PREREQ / "qemu-identity-prerequisites.patch")

        def added(path):
            return b"".join(text for _, hunks in [parsed[path]] for _, _, body in hunks
                            for tag, text in body if tag == b"+").decode()

        kconfig, meson = added("hw/vmapple/Kconfig"), added("hw/vmapple/meson.build")
        self.assertRegex(kconfig, r"config VMAPPLE_IDENTITY\n\s+bool\n\s+depends on GNUTLS\n")
        self.assertIn("select VMAPPLE_IDENTITY if GNUTLS", kconfig)
        self.assertIn("when: [gnutls, 'CONFIG_VMAPPLE_IDENTITY'], if_true: files('apple-identity.c')", meson)
        for symbol, source in (("VMAPPLE_DMA_MAILBOX", "dma-mailbox.c"),
                               ("VMAPPLE_FAIRPLAY", "apple-fairplay.c")):
            with self.subTest(symbol=symbol):
                self.assertIn(f"imply {symbol}\n", kconfig)
                self.assertIn(f"when: 'CONFIG_{symbol}', if_true: files('{source}')", meson)
        self.assertNotIn("when: 'CONFIG_VMAPPLE', if_true: files('dma-mailbox.c')", meson)
        vmapple = (IDENTITY / "vmapple.c").read_text(encoding="utf-8")
        setter = vmapple.split("static void vmapple_set_identity(", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("!object_class_by_name(TYPE_APPLE_IDENTITY_PCI)", setter)
        self.assertIn("error_setg(errp", setter)
        mailbox = vmapple.split('getenv("OMVM_MAILBOX")', 1)[1].split("sysbus_create_simple", 1)[0]
        self.assertIn("!object_class_by_name(TYPE_DMA_MAILBOX)", mailbox)
        flat = " ".join(self.readme().split())
        self.assertIn("refuses `identity=on` with an error instead of aborting", flat)

    def test_qemu_aes_corrections_are_opt_in_and_consistent(self):
        """Inspect the AES patch's result lines: CMD_IV and CMD_STORE_IV share
        one IV-context decoder, and every guest-visible correction is gated on
        x-command-context, which defaults to off."""
        patch = IDENTITY / "qemu-aes-command-context.patch"
        parsed = parse_patch(patch)
        self.assertEqual(sorted(parsed), ["hw/vmapple/aes.c", "hw/vmapple/trace-events"])
        added = [text.decode() for _, _, body in parsed["hw/vmapple/aes.c"][1]
                 for tag, text in body if tag == b"+"]
        removed = [text.decode() for _, _, body in parsed["hw/vmapple/aes.c"][1]
                   for tag, text in body if tag == b"-"]
        joined = "".join(added)
        self.assertIn('DEFINE_PROP_BOOL("x-command-context", AESState, command_context, false)', joined)
        self.assertIn("device_class_set_props(dc, aes_properties);", joined)
        self.assertEqual(joined.count("uint32_t ctxt = cmd_iv_context(s, cmd);"), 2)
        self.assertNotIn("CMD_STORE_IV_CONTEXT_MASK", joined)
        decoder = joined.split("static uint32_t cmd_iv_context(", 1)[1].split("\n}\n", 1)[0]
        self.assertRegex(decoder, r"s->command_context \? CMD_IV_CONTEXT_FIELD_MASK\s*: CMD_IV_CONTEXT_MASK")
        self.assertFalse(any("define CMD_IV_CONTEXT_MASK" in line for line in removed + added))
        self.assertRegex(joined, r"ctxt_iv = s->command_context \?\s*\(cmd & CMD_DATA_IV_CTX_MASK\)")
        self.assertIn("if (s->command_context && key_len < s->key[ctxt].key_len)", joined)
        header = patch.read_text(encoding="utf-8").split("\ndiff --git ", 1)[0]
        flat = " ".join(header.split())
        self.assertNotIn("bit 26 or 28", flat)
        self.assertIn("bit 28 is the opcode's low bit", flat)
        self.assertIn("-global apple-aes.x-command-context=on", flat)
        self.assertEqual(index_blobs(patch)["hw/vmapple/aes.c"][0], "9eed057eab")

    def test_virtio_qmp_backport_blobs(self):
        """The backport names upstream's commit and the blobs its hunk maps."""
        patch = IDENTITY / "virtio-qmp-backend-features.patch"
        text = patch.read_text(encoding="utf-8")
        self.assertIn("b501f21312d88ce8bfce08d91e9b3206cefec0a7", text)
        self.assertEqual(index_blobs(patch), {"hw/virtio/virtio-qmp.c": ("5aaeebdd96", "8b7cd7a310")})
        self.assertIn("(blob 5aaeebdd96 -> 8b7cd7a310)", text)


class OverlayProvenanceTest(ProvenanceTestCase):
    """contrib/apple-services/provenance.json: the overlay's own manifest."""

    MANIFEST = APPLE / "provenance.json"

    def readme(self):
        return (APPLE / "README.md").read_text(encoding="utf-8")

    def dependency(self, name):
        found = [d for d in self.data["dependencies"] if d["name"] == name]
        self.assertEqual(len(found), 1, name)
        return found[0]

    def test_every_added_file_hash_and_mode(self):
        """git_mode is checked against the git index (what a commit records);
        only files not yet in the index, or a tree outside git, fall back to
        the filesystem's exec bit."""
        modes = git_index_modes("contrib/apple-services") or {}
        for entry in self.data["added_files"]:
            with self.subTest(path=entry["path"]):
                path = APPLE / entry["path"]
                self.assertHashOf(path, entry["published_sha256"])
                self.assertHex64(entry["source_sha256"], entry["path"])
                mode = modes.get(f"contrib/apple-services/{entry['path']}")
                if mode is None:
                    mode = "100755" if path.stat().st_mode & 0o111 else "100644"
                self.assertEqual(entry["git_mode"], mode)
                if entry["source_bytes_preserved"]:
                    self.assertEqual(entry["source_sha256"], entry["published_sha256"])
                else:
                    self.assertNotEqual(entry["source_sha256"], entry["published_sha256"])
                    self.assertTrue(entry.get("change"), f"{entry['path']}: a variant needs a change note")

    def test_modified_source_patch_hash(self):
        rec = self.data["modified_source_patch"]
        self.assertIsInstance(rec, dict)
        self.assertHashOf(APPLE / rec["path"], rec["sha256"])
        listed = [f["path"] for f in rec["files"]]
        self.assertEqual(listed, touched(APPLE / rec["path"]))
        for f in rec["files"]:
            self.assertHex64(f["reconstructed_sha256"], f["path"])

    def test_byte_identical_count_matches_entries(self):
        preserved = sum(1 for e in self.data["added_files"] if e["source_bytes_preserved"])
        check = self.validation("upstream_overlay_reconstruction")
        self.assertEqual(check["byte_identical_files"], preserved)

    def test_variant_categories_partition_the_variants(self):
        """Each variant is in exactly one category, and only variants are listed."""
        check = self.validation("upstream_overlay_reconstruction")
        categories = ("documentation_only_variants", "integration_context_variants",
                      "post_publication_fix_variants")
        variants = {e["path"] for e in self.data["added_files"] if not e["source_bytes_preserved"]}
        seen = {}
        for name in categories:
            for path in check[name]:
                with self.subTest(category=name, path=path):
                    self.assertNotIn(path, seen, f"also in {seen.get(path)}")
                    self.assertIn(path, variants)
                    seen[path] = name
        self.assertEqual(set(seen), variants, "every variant is listed under a category")
        for path in check["documentation_only_variants"]:
            with self.subTest(documentation_only=path):
                self.assertRegex(path, r"\.md$", "only prose files can be documentation-only")

    def test_paths_exist_and_are_unique(self):
        paths = [e["path"] for e in self.data["added_files"]]
        self.assertEqual(len(paths), len(set(paths)))
        for rel in paths:
            self.assertTrue((APPLE / rel).is_file(), rel)

    def test_referenced_paths_exist(self):
        ipatool = self.dependency("ipatool")
        for rel in (ipatool["notice"], ipatool["patch"], self.data["prerequisites"]["path"]):
            with self.subTest(path=rel):
                self.assertTrue((APPLE / rel).is_file(), rel)

    def test_durable_state_files_match_the_shipped_patch(self):
        check = self.validation("ipatool_patch_application")
        ipatool = self.dependency("ipatool")
        self.assertEqual(check["upstream_commit"], ipatool["base_commit"])
        cumulative = parse_patch(APPLE / ipatool["patch"])
        incremental = parse_patch(FAIRPLAY / "multi-client-serialization.patch")
        self.assertTrue(check["durable_state_files"])
        for f in check["durable_state_files"]:
            with self.subTest(path=f["path"]):
                self.assertNotIn(f["path"], incremental, "the incremental patch must not change it")
                self.assertEqual(hashlib.sha256(new_file_bytes(cumulative, f["path"])).hexdigest(),
                                 f["sha256"])

    def test_commit_ids_agree_across_manifests(self):
        prereq = json.loads((PREREQ / "provenance.json").read_text(encoding="utf-8"))
        multi = json.loads((FAIRPLAY / "multi-client-provenance.json").read_text(encoding="utf-8"))
        qemu = self.dependency("QEMU Reims")
        ipatool = self.dependency("ipatool")
        linux = self.dependency("Linux SEP and AES integration")
        fields = []
        for name, data in (("provenance.json", self.data), ("prerequisites/provenance.json", prereq),
                           ("multi-client-provenance.json", multi)):
            fields.extend((name + where, value) for where, value in walk_commit_fields(data))
        self.assertGreaterEqual(len(fields), 10)
        for where, value in fields:
            with self.subTest(field=where):
                self.assertRegex(value, r"^[0-9a-f]{40}$")
        self.assertEqual(qemu["base_commit"], prereq["qemu_public_base"]["base_commit"])
        prereq_qemu = prereq_patch(prereq, "qemu-identity-prerequisites.patch")
        self.assertEqual(qemu["base_commit"], prereq_qemu["base_commit"])
        self.assertEqual(qemu["repository"], prereq["qemu_public_base"]["repository"])
        local = qemu["fairplay_frontend_and_qmp_revision"]
        self.assertEqual(local, prereq["qemu_public_base"]["resulting_local_commit"])
        self.assertEqual(local, prereq_qemu["local_integration_commit"])
        self.assertEqual(local, self.validation("qemu_ofr2_patch_application_and_compiler_syntax")["qemu_revision"])
        self.assertEqual(ipatool["base_commit"], multi["upstream_commit"])
        self.assertEqual(ipatool["repository"], multi["upstream"])
        self.assertEqual(linux["base_commit"], prereq["linux_sep_export"]["base_commit"])
        self.assertEqual(linux["repository"], prereq["linux_sep_export"]["repository"])
        self.assertEqual(linux["base_branch"], prereq["linux_sep_export"]["base_branch"])

    def test_readme_commit_ids_and_counts_match_the_manifests(self):
        text = self.readme()
        flat = " ".join(text.split())
        prereq = json.loads((PREREQ / "provenance.json").read_text(encoding="utf-8"))
        multi = json.loads((FAIRPLAY / "multi-client-provenance.json").read_text(encoding="utf-8"))
        known = manifest_commits(self.data, prereq, multi)
        for commit in HEX40.findall(text):
            self.assertIn(commit, known, f"README commit {commit} is not in a manifest")
        for commit in (self.data["upstream"]["base_commit"], self.data["source_commit"],
                       self.dependency("ipatool")["base_commit"],
                       self.dependency("QEMU Reims")["base_commit"],
                       self.dependency("QEMU Reims")["fairplay_frontend_and_qmp_revision"]):
            self.assertIn(commit, text)
        preserved = sum(1 for e in self.data["added_files"] if e["source_bytes_preserved"])
        self.assertIn(f"Only {preserved} of the {len(self.data['added_files'])} added files", flat)
        self.assertEqual(number_in(text, "recorded incremental output files"),
                         len(multi["result_file_sha256"]))
        self.assertNotIn("reconstruct the original source checkpoint exactly", flat)
        self.assertNotIn("match their source bytes", flat)

    def test_limits_qualify_the_superseded_sep_compile(self):
        """The 2026-12-08 compile limit does not claim the 2026-12-09 SEP patches compiled."""
        compiled = [l for l in self.data["limits"] if "compiled for arm64" in l]
        self.assertEqual(len(compiled), 1)
        flat = " ".join(compiled[0].split())
        self.assertIn("superseded prototype only", flat)
        self.assertIn("regenerated on 2026-12-09", flat)
        self.assertIn("not compiled", flat)
        self.assertIn("the QEMU identity files of that date compiled", flat)
        resync = [" ".join(l.split()) for l in self.data["limits"] if "2026-12-10 kernel 7.3 resync" in l]
        self.assertEqual(len(resync), 1)
        prereq = json.loads((PREREQ / "provenance.json").read_text(encoding="utf-8"))
        for name in ("aes-snapshot/", "0001-arm64-dts-apple-j314c-add-aes-irq.patch",
                     "linux-sep-prerequisites.patch", prereq["linux_sep_export"]["base_commit"],
                     prereq["linux_sep_export"]["source_commit"], "not compiled"):
            self.assertIn(name, resync[0])

    def test_limits_cover_the_published_identity_revision(self):
        """The newest audit round named in an identity source's change note has
        a limit that says how that revision was (or was not) compiled, naming
        every identity C source and header."""
        import re
        ids = [e for e in self.data["added_files"]
               if e["path"].startswith("patches/identity-20261110/") and e["path"].endswith((".c", ".h"))]
        newest = max(int(n) for e in ids for n in re.findall(r"Round (\d+)", e.get("change", "")))
        covering = [" ".join(l.split()) for l in self.data["limits"] if f"Round {newest} revisions" in l]
        self.assertEqual(len(covering), 1, f"no limit describes the Round {newest} identity revisions")
        for e in ids:
            with self.subTest(path=e["path"]):
                self.assertIn(Path(e["path"]).name, covering[0])
        self.assertIn("-Werror", covering[0])

    def ofr2(self):
        """The OFR2 patch applied to the shipped apple-fairplay.c, offline."""
        check = self.validation("qemu_ofr2_patch_application_and_compiler_syntax")
        source = APPLE / check["applies_to"]
        patch = FAIRPLAY / "qemu-ofr2-completion.patch"
        text = patch.read_bytes()
        self.assertTrue(text.startswith(b"--- a/hw/vmapple/apple-fairplay.c\n"))
        with tempfile.TemporaryDirectory() as tmp:
            framed = Path(tmp) / "ofr2.patch"
            framed.write_bytes(b"diff --git a/hw/vmapple/apple-fairplay.c b/hw/vmapple/apple-fairplay.c\n" + text)
            parsed = parse_patch(framed)
        self.assertEqual(sorted(parsed), ["hw/vmapple/apple-fairplay.c"])
        return check, source, apply_hunks(source.read_bytes(), parsed["hw/vmapple/apple-fairplay.c"][1])

    def test_ofr2_patch_applies_to_the_shipped_fairplay_source(self):
        check, source, result = self.ofr2()
        published = {e["path"]: e["published_sha256"] for e in self.data["added_files"]}
        self.assertIn(check["applies_to"], published)
        self.assertHashOf(source, published[check["applies_to"]])
        self.assertHashOf(FAIRPLAY / "qemu-ofr2-completion.patch",
                          published["patches/standalone-fairplay/qemu-ofr2-completion.patch"])
        self.assertEqual(hashlib.sha256(result).hexdigest(), check["result_sha256"])

    def test_ofr2_frontend_accepts_only_the_adapter_framing(self):
        """Compile the patched fp_valid_reply_header and run it on the frames the
        adapter may and may not send. The OFR2 status word is not checked: a
        nonzero core status is accepted, as the README and the manifest say."""
        cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
        if cc is None:
            self.skipTest("no C compiler")
        check, _, result = self.ofr2()
        text = result.decode()
        start = text.index("static bool fp_valid_reply_header(")
        function = text[start:text.index("\n}\n", start) + 3]
        self.assertNotIn("header + 8", function.split('"OFR2"', 1)[1].split("}", 1)[0])
        harness = r"""
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
static uint32_t ldl_le_p(const void *p)
{
    const unsigned char *b = p;
    return b[0] | b[1] << 8 | b[2] << 16 | (uint32_t)b[3] << 24;
}
""" + function + r"""
static int frame(const char *magic, uint32_t stage, uint32_t status, uint32_t length,
                 bool queue0, uint32_t input_length, uint32_t capacity)
{
    unsigned char h[16];
    uint32_t words[3] = {stage, status, length};
    memcpy(h, magic, 4);
    for (int w = 0; w < 3; w++) {
        for (int i = 0; i < 4; i++) {
            h[4 + 4 * w + i] = words[w] >> (8 * i);
        }
    }
    return fp_valid_reply_header(h, queue0, input_length, capacity);
}
int main(void)
{
    printf("%d%d%d%d%d%d%d%d%d%d%d%d%d\n",
           frame("OFR2", 0, 0, 4, true, 4, 64),          /* queue-0 completion */
           frame("OFR2", 0, 0xffffcfc7u, 4, true, 4, 64), /* nonzero core status */
           frame("OFR2", 0, 0, 4, false, 4, 64),         /* queue 3 */
           frame("OFR2", 0, 0, 3, true, 4, 64),          /* wrong length */
           frame("OFR2", 1, 0, 4, true, 4, 64),          /* nonzero stage */
           frame("OFR2", 0, 0, 0, true, 0, 64),          /* empty request */
           frame("OFR2", 0, 0, 80, true, 80, 64),        /* past capacity */
           frame("OFR1", 0, 0, 8, false, 4, 64),         /* queue-3 success */
           frame("OFR1", 0, 0, 8, true, 4, 64),          /* OFR1 on queue 0 */
           frame("OFR1", 0, 5, 0, false, 4, 64),         /* OFR1 nonzero status */
           frame("OFR1", 1, 0, 0, false, 4, 64),         /* OFR1 nonzero stage */
           frame("OFR1", 0, 0, 65, false, 4, 64),        /* OFR1 past capacity */
           frame("OFR3", 0, 0, 4, true, 4, 64));         /* unknown magic */
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            src, exe = Path(tmp) / "ofr2.c", Path(tmp) / "ofr2"
            src.write_text(harness, encoding="utf-8")
            subprocess.run([cc, "-std=c11", "-Wall", "-Werror", "-o", exe, src],
                           check=True, capture_output=True)
            out = subprocess.run([exe], check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(out, "1100000110000")
        self.assertIn("does not read OFR2's status word", check["status_word"])
        flat = " ".join(self.readme().split())
        self.assertIn("The frontend does not read the `OFR2` status word", flat)
        self.assertIn("QEMU neither logs nor traces it", flat)

    def test_anchored_files_hash_and_coverage(self):
        """The sub-manifests and the ipatool license notice are anchored here by hash."""
        anchored = self.data["hash_coverage"]["anchored_files"]
        paths = [a["path"] for a in anchored]
        self.assertEqual(sorted(paths), ["licenses/ipatool-MIT.txt",
                                         "patches/standalone-fairplay/multi-client-provenance.json",
                                         "prerequisites/provenance.json"])
        for a in anchored:
            with self.subTest(path=a["path"]):
                self.assertHashOf(APPLE / a["path"], a["sha256"])
                self.assertNotIn(a["path"], self.data["hash_coverage"]["not_hashed"])
        self.assertEqual(self.data["prerequisites"]["path"], "prerequisites/provenance.json")
        self.assertEqual(self.dependency("ipatool")["notice"], "licenses/ipatool-MIT.txt")

    def test_hash_coverage_accounts_for_every_file(self):
        """Every file in the overlay is hashed by a manifest or listed as not hashed."""
        if git_checkout_root() is None:
            self.skipTest("git is missing or the repository is not its own git checkout")
        listing = subprocess.run(
            ["git", "-C", ROOT, "ls-files", "-z", "-co", "--exclude-standard", "--",
             "contrib/apple-services"],
            capture_output=True, check=True).stdout
        files = {str(Path(p.decode()).relative_to("contrib/apple-services"))
                 for p in listing.split(b"\0") if p and (ROOT / p.decode()).exists()}
        prereq = json.loads((PREREQ / "provenance.json").read_text(encoding="utf-8"))
        multi = json.loads((FAIRPLAY / "multi-client-provenance.json").read_text(encoding="utf-8"))
        hashed = {e["path"] for e in self.data["added_files"]}
        hashed.add(self.data["modified_source_patch"]["path"])
        hashed.update(f"prerequisites/{p['path']}" for p in prereq["patches"])
        hashed.add(os.path.normpath(f"prerequisites/{prereq['linux_sep_export']['path']}"))
        hashed.update(f"patches/standalone-fairplay/{name}" for name in multi["patch_sha256"])
        hashed.update(a["path"] for a in self.data["hash_coverage"]["anchored_files"])
        not_hashed = set(self.data["hash_coverage"]["not_hashed"])
        self.assertEqual(hashed & not_hashed, set())
        self.assertEqual(files - hashed - not_hashed, set(), "unaccounted files")
        self.assertEqual((hashed | not_hashed) - files, set(), "listed files that do not exist")


class MultiClientProvenanceTest(ProvenanceTestCase):
    """patches/standalone-fairplay/multi-client-provenance.json."""

    MANIFEST = FAIRPLAY / "multi-client-provenance.json"

    def test_patch_hashes_and_order(self):
        self.assertEqual(self.data["apply_order"],
                         ["ipatool-linux-experiment.patch", "multi-client-serialization.patch"])
        self.assertEqual(sorted(self.data["patch_sha256"]), sorted(self.data["apply_order"]))
        for name, digest in self.data["patch_sha256"].items():
            with self.subTest(patch=name):
                self.assertHashOf(FAIRPLAY / name, digest)
        overlay = json.loads((APPLE / "provenance.json").read_text(encoding="utf-8"))
        published = {e["path"]: e["published_sha256"] for e in overlay["added_files"]}
        self.assertEqual(self.data["patch_sha256"]["ipatool-linux-experiment.patch"],
                         published["patches/standalone-fairplay/ipatool-linux-experiment.patch"])

    def test_recorded_files_are_what_the_incremental_patch_touches(self):
        incremental = parse_patch(FAIRPLAY / "multi-client-serialization.patch")
        base, result = self.data["base_file_sha256"], self.data["result_file_sha256"]
        self.assertEqual(sorted(base), sorted(result))
        self.assertEqual(sorted(result), sorted(incremental))
        for path, (is_new, _) in incremental.items():
            with self.subTest(path=path):
                self.assertEqual(base[path] is None, is_new, "null base hash iff the patch creates the file")
                if base[path] is not None:
                    self.assertHex64(base[path], path)
                self.assertHex64(result[path], path)

    def test_build_and_artifacts_match_the_helper_pins(self):
        """The pinned diagnostic build is one the helper accepts, with the
        capabilities it requires; the build section names a reproducible
        static linux/arm64 Go build."""
        build, artifacts = self.data["build"], self.data["artifacts"]
        self.assertRegex(build["go"], r"^go1\.\d+\.\d+$")
        self.assertEqual((build["goos"], build["goarch"], build["cgo_enabled"]), ("linux", "arm64", "0"))
        self.assertEqual(sorted(build["flags"]), ["-buildvcs=false", "-trimpath"])
        self.assertEqual(sorted(artifacts), ["omvm-fairplay-linux", "omvm-uid1-diagnostic"])
        for name, artifact in artifacts.items():
            with self.subTest(artifact=name):
                self.assertHex64(artifact["sha256"], name)
                self.assertIsInstance(artifact["size"], int)
                self.assertGreater(artifact["size"], 0)
                self.assertIs(artifact["stderr_empty"], True)
                self.assertEqual(artifact["capabilities"],
                                 {"schema_version": 1, "device_aes_arbitration": "transaction-flock-v1"})
        self.assertIn("tools/omvm-uid1-diagnostic/main.go", self.data["result_file_sha256"])
        spec = importlib.util.spec_from_file_location("apple_helpers_pins", ROOT / "share" / "apple-helpers.py")
        helpers = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helpers)
        self.assertIn(artifacts["omvm-uid1-diagnostic"]["sha256"], helpers.REVIEWED_DIAGNOSTIC_SHA256)

    def test_base_and_result_hashes_offline(self):
        """Rebuild and hash every recorded file the patches alone determine: one
        the incremental patch creates, or one the cumulative patch creates. A
        file that only exists upstream needs the ipatool tree and is skipped."""
        cumulative = parse_patch(FAIRPLAY / "ipatool-linux-experiment.patch")
        incremental = parse_patch(FAIRPLAY / "multi-client-serialization.patch")
        for path, (is_new, hunks) in incremental.items():
            with self.subTest(path=path):
                if is_new:
                    before = b""
                elif path in cumulative and cumulative[path][0]:
                    before = new_file_bytes(cumulative, path)
                    self.assertEqual(hashlib.sha256(before).hexdigest(),
                                     self.data["base_file_sha256"][path])
                else:
                    self.skipTest(f"{path} needs the upstream ipatool tree")
                after = apply_hunks(before, hunks)
                self.assertEqual(hashlib.sha256(after).hexdigest(),
                                 self.data["result_file_sha256"][path])


if __name__ == "__main__":
    unittest.main()
