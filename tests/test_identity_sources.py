#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Host-only checks of the QEMU identity sources under contrib/apple-services.

No QEMU tree is needed. Two kinds of check:

- Source assertions for invariants the 2026-12-08 s07/s09 audit fixed (the
  mailbox's 64-bit length and RAM-only DMA, no constant host key, diagnostics
  only behind OMVM_IDENTITY_TRACE, the cfg patch's gate and stable host build,
  and so on).
- Small C harnesses, compiled with $CC (split like a shell word list) or
  else the first of cc/gcc/clang on PATH; skipped, saying so, when there is
  none. They take the pure functions out of the published sources by
  their `omvm-test: begin/end NAME` markers, or out of cfg-host-identity.patch
  by function name, and run them against synthetic values: the mailbox length
  rules, header_is_valid() on the reply shapes the device sends, the SysCfg
  encoder and vmapple_cfg_apply_host_identity().
"""
import hashlib
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
IDENTITY = ROOT / "contrib" / "apple-services" / "patches" / "identity-20261110"
MAILBOX_C = IDENTITY / "dma-mailbox.c"
MAILBOX_H = IDENTITY / "dma-mailbox.h"
IDENTITY_C = IDENTITY / "apple-identity.c"
IDENTITY_H = IDENTITY / "apple-identity.h"
VMAPPLE_C = IDENTITY / "vmapple.c"
CFG_PATCH = IDENTITY / "cfg-host-identity.patch"
README = IDENTITY / "README.md"


def find_cc():
    """$CC as an argv (it may carry flags, e.g. "ccache gcc"), else cc/gcc/clang."""
    env = os.environ.get("CC", "").strip()
    if env:
        return shlex.split(env)
    found = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    return [found] if found else None


CC = find_cc()

# The harness checks behaviour, not style, so it does not use a blanket
# -Werror: a warning a newer gcc or clang adds for unrelated reasons would
# fail the suite while the sources are fine (the real QEMU build already
# compiles them with -Werror; see prerequisites/provenance.json). Only the
# warnings that mean the extracted code or the stubs around it are wrong are
# promoted to errors; everything else is still printed.
CFLAGS = ["-std=gnu11", "-Wall", "-Wno-unused-function",
          "-Werror=implicit-function-declaration", "-Werror=implicit-int",
          "-Werror=incompatible-pointer-types", "-Werror=int-conversion",
          "-Werror=format", "-Werror=return-type", "-Werror=uninitialized"]

# Calls that reach stderr or the QEMU log (-d guest_errors, -D file).
QEMU_LOG_CALL = re.compile(
    r"\b(?:qemu_log(?:_mask)?|qemu_printf|error_v?report(?:_once)?|warn_v?report(?:_once)?"
    r"|info_v?report|error_printf|error_vprintf|monitor_printf|g_printerr|g_message"
    r"|g_warning|fprintf\s*\(\s*stderr)\s*[(,]([^;]*?);", re.S)


def id_lines_outside_trace(src):
    """Log/report calls whose message starts with an ID* tag."""
    bad = []
    for m in QEMU_LOG_CALL.finditer(src):
        lit = re.search(r'"((?:[^"\\]|\\.)*)"', m.group(1))
        if lit and lit.group(1).startswith("ID"):
            bad.append(m.group(0).split("\n", 1)[0].strip())
    return bad


def text(path):
    return Path(path).read_text(encoding="utf-8")


def marked(path, name):
    """The source between `omvm-test: begin NAME` and `omvm-test: end NAME`."""
    src = text(path)
    begin, end = f"/* omvm-test: begin {name} */", f"/* omvm-test: end {name} */"
    if src.count(begin) != 1 or src.count(end) != 1:
        raise ValueError(f"need exactly one pair of {name} markers in {path.name}")
    return src.split(begin, 1)[1].split(end, 1)[0]


def function(src, signature):
    """One C function: from `signature` to the first line that is exactly `}`."""
    start = src.index(signature)
    end = src.index("\n}\n", start) + 3
    return src[start:end]


def patch_added_function(signature):
    """A function cfg-host-identity.patch adds, as plain C (leading + removed)."""
    lines = [l[1:] for l in text(CFG_PATCH).splitlines() if l.startswith("+") and not l.startswith("+++")]
    return function("\n".join(lines) + "\n", signature)


def header_defines(path):
    """Single-line object-like #defines of apple-identity.h, comments stripped."""
    out = []
    for line in text(path).splitlines():
        m = re.match(r"#define (APPLE_\w+)\s+(.+)$", line)
        if m and not m.group(2).rstrip().endswith("\\"):
            value = re.sub(r"/\*.*?\*/", "", m.group(2)).strip()
            if value:
                out.append(f"#define {m.group(1)} {value}")
    return "\n".join(out) + "\n"


LE_HELPERS = r"""
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#define MIN(a, b) ((a) < (b) ? (a) : (b))
static void stl_le_p(void *p, uint32_t v) { uint8_t *b = p; for (int i = 0; i < 4; i++) b[i] = v >> (8 * i); }
static void stq_le_p(void *p, uint64_t v) { uint8_t *b = p; for (int i = 0; i < 8; i++) b[i] = v >> (8 * i); }
static uint32_t ldl_le_p(const void *p) { const uint8_t *b = p; uint32_t v = 0; for (int i = 3; i >= 0; i--) v = v << 8 | b[i]; return v; }
"""


class SourceTestCase(unittest.TestCase):
    def setUp(self):
        self.mailbox = text(MAILBOX_C)
        self.identity = text(IDENTITY_C)
        self.cfg = text(CFG_PATCH)


class TestMailboxSource(SourceTestCase):
    def test_length_is_64_bit(self):
        self.assertIn("len = ldq_le_p(hdr + REQ_LEN);", self.mailbox)
        self.assertIn("stq_le_p(hdr + REQ_LEN, reply_len);", self.mailbox)
        self.assertNotRegex(self.mailbox, r"(ldl|stl)_le_p\(hdr \+ REQ_LEN")

    def test_no_constant_host_key(self):
        self.assertNotIn("default_host_key", self.mailbox)
        self.assertNotIn("0x41, 0x56, 0x50, 0x48", self.mailbox)
        realize = function(self.mailbox, "static void mailbox_realize(")
        self.assertIn("s->host_key_len = 0;", realize)
        self.assertIn("key_len == 0 || key_len > key_cap", self.mailbox)

    def test_machine_sets_no_key_without_a_uuid(self):
        # vmapple.c gives the mailbox its key only from a nonzero machine
        # uuid: uuid=0 would hand every such VM the same 20 zero bytes.
        vmapple = text(VMAPPLE_C)
        cfg = function(vmapple, "static bool create_cfg(")
        self.assertEqual(cfg.count("host_key_len = "), 1)
        guarded = cfg.split("if (vms->uuid) {", 1)
        self.assertEqual(len(guarded), 2, "the host key must be set under if (vms->uuid)")
        self.assertIn("apple_identity_legacy_udid(vms->uuid, mbs->host_key);\n"
                      "            mbs->host_key_len = APPLE_IDENTITY_UDID_LEN;", guarded[1].split("} else {", 1)[0])
        # One derivation for both users (no hand copy to drift).
        self.assertNotIn(">> ((i % 8) * 8)", vmapple)
        self.assertNotIn(">> ((i % 8) * 8)", self.identity)
        self.assertIn("apple_identity_legacy_udid(s->ecid, s->udid);", self.identity)

    def test_only_8_byte_accesses(self):
        ops = self.mailbox.split("static const MemoryRegionOps mailbox_ops", 1)[1].split("};", 1)[0]
        self.assertIn(".valid = { .min_access_size = 8, .max_access_size = 8 }", ops)
        self.assertIn(".impl = { .min_access_size = 8, .max_access_size = 8 }", ops)

    def test_dma_only_into_guest_ram(self):
        complete = function(self.mailbox, "static void mailbox_complete(")
        self.assertIn("!mailbox_is_ram(req, sizeof(hdr))", complete)
        self.assertLess(complete.index("!mailbox_is_ram(buf, copy)"),
                        complete.index("s->host_key,"))
        is_ram = function(self.mailbox, "static bool mailbox_is_ram(")
        for check in ("memory_region_is_ram(sec.mr)", "!memory_region_is_ram_device(sec.mr)",
                      "!memory_region_is_rom(sec.mr)", "memory_region_unref(sec.mr)"):
            self.assertIn(check, is_ram)

    def test_logging_is_opt_in(self):
        """Every mailbox line is guest-triggerable, so all of them go to the
        opt-in trace: nothing reaches stderr or the QEMU log, even with
        -d guest_errors."""
        self.assertNotIn("fprintf(stderr", self.mailbox)
        self.assertNotIn("LOG_UNIMP", self.mailbox)
        self.assertNotIn("LOG_GUEST_ERROR", self.mailbox)
        self.assertNotRegex(self.mailbox, r"\bqemu_log(_mask)?\s*\(")
        self.assertNotRegex(self.mailbox, r"\b(error|warn|info)_v?report\s*\(")
        self.assertEqual(id_lines_outside_trace(self.mailbox), [])
        complete = function(self.mailbox, "static void mailbox_complete(")
        self.assertIn('mailbox_trace("IDMAILBAD', complete)
        self.assertIn('mailbox_trace("IDMAILDONE', complete)
        self.assertIn('getenv("OMVM_IDENTITY_TRACE")', self.mailbox)
        self.assertIn("O_NOFOLLOW", self.mailbox)

    def test_no_missing_research_citation(self):
        self.assertNotIn("research/", self.mailbox)
        self.assertNotIn("research/", text(MAILBOX_H))


class TestIdentitySource(SourceTestCase):
    def test_no_stderr_diagnostics(self):
        """Every ID* line goes through idlog(), which writes only to the
        OMVM_IDENTITY_TRACE file: none reaches stderr or the QEMU log."""
        self.assertNotIn("fprintf(stderr", self.identity)
        self.assertNotIn("g_printerr", self.identity)
        self.assertIn('#define IDLOG_ENV "OMVM_IDENTITY_TRACE"', self.identity)
        self.assertEqual(id_lines_outside_trace(self.identity), [])
        self.assertIn('idlog("IDREALIZE called\\n");', self.identity)

    def test_cert_trace_has_no_path_or_pointer(self):
        """IDCERT says only whether a key path is set and a cert cached: the
        key path and host heap addresses stay out of every log."""
        line = self.identity.split('"IDCERT', 1)[1].split(";", 1)[0]
        self.assertTrue(self.identity.split('"IDCERT', 1)[0].endswith("idlog("))
        self.assertNotIn("%p", line)
        self.assertNotIn("%s", line.replace("key=%s", ""))
        self.assertIn('kp ? "set" : "unset"', line)

    def test_id_line_check_catches_bypasses(self):
        for call in ('qemu_log_mask(LOG_GUEST_ERROR, "IDCERT x=%s\\n", kp);',
                     'qemu_log_mask(LOG_GUEST_ERROR,\n    "IDREALIZE called\\n");',
                     'error_report("IDFOO");', 'warn_report("IDBAR %d", 1);',
                     'qemu_log("IDX\\n");', 'fprintf(stderr, "IDY\\n");'):
            self.assertEqual(len(id_lines_outside_trace(call)), 1, call)
        for call in ('idlog("IDCERT\\n");', 'qemu_log_mask(LOG_GUEST_ERROR, "%s: bad\\n", f);',
                     'mailbox_trace("IDMAILDONE\\n");'):
            self.assertEqual(id_lines_outside_trace(call), [], call)

    def test_command_log_is_sanitised(self):
        block = self.identity.split('idlog("IDCMD', 1)[0][-600:]
        self.assertIn("g_ascii_isprint(cmd[k])", block)
        self.assertIn("char shown[65];", block)

    def test_syscfg_builder_zeroes_and_is_consistent(self):
        enc = marked(IDENTITY_C, "identity_syscfg_encode")
        self.assertIn("memset(blob, 0, cap);", enc)
        self.assertIn("memcpy(p + APPLE_SYSCFG_ENTRY_SIZE,", enc)
        self.assertNotIn("p + 8, entries", enc)
        self.assertNotIn("APPLE_IDENTITY_MAXMSG", self.identity)
        self.assertIn("#define APPLE_IDENTITY_SYSCFG_MAX_SIZE APPLE_IDENTITY_MEM_SIZE", self.identity)

    def test_handshake_refusals(self):
        handle = function(self.identity, "static void identity_handle_request(")
        second = handle.split("second handshake while already negotiated", 1)[1]
        self.assertTrue(second.lstrip().startswith('\\n",'))
        self.assertIn("identity_request_complete(req, 0);\n        return;", second.split("if (req_hdr.message_len", 1)[0])
        wrong = handle.split("protocol version %u, need %d", 1)[1].split("s->guest_protocol_version = version;", 1)[0]
        self.assertIn("identity_request_complete(req, 0);", wrong)

    def test_replies_set_matching_message_len(self):
        answer = function(self.identity, "static void identity_answer(AppleIdentityRequest *req)\n{")
        self.assertNotIn("reply.message_len = req->message_len;\n\n", answer)
        self.assertIn("reply.message_len = sizeof(ver);\n        reply.transport_len = sizeof(reply) + sizeof(ver);", answer)
        self.assertIn("reply.message_len = 0;\n        reply.transport_len = sizeof(reply);", answer)

    def test_guest_ecid_must_match(self):
        capture = function(self.identity, "static bool identity_capture_guest_parameters(")
        self.assertIn("if (!s->ecid || ldq_le_p(body + 4) != s->ecid) {", capture)
        self.assertLess(capture.index("!= s->ecid"), capture.index("s->guest_parameters_valid = true;"))

    def test_archive_build_is_not_host_kernel(self):
        self.assertNotIn("uname(", self.identity)
        self.assertNotIn("utsname", self.identity)
        self.assertIn('#define IDENTITY_HOST_BUILD_DEFAULT "26B123"', self.identity)

    def test_chain_must_fit_the_replies(self):
        load = function(self.identity, "static bool identity_load_external(")
        self.assertIn("> APPLE_IDENTITY_TUN_PLIST_MAX", load)
        self.assertLess(load.index("> APPLE_IDENTITY_TUN_PLIST_MAX"), load.index("s->external_mode = true;"))

    def test_ca_key_set_before_key_id(self):
        self.assertLess(self.identity.index("gnutls_x509_crt_set_key(ca, cakey)"),
                        self.identity.index("gnutls_x509_crt_get_key_id(ca,"))

    def test_no_noop_builtin_property(self):
        self.assertNotIn('object_property_add_bool(OBJECT(obj), "built-in"', self.identity)
        self.assertNotIn('object_property_set_bool(OBJECT(obj), "built-in"', self.identity)

    def test_fdt_poll_is_bounded(self):
        self.assertNotIn("16ULL << 30", self.identity)
        self.assertIn("#define APPLE_DT_SCAN_MAX (1ULL << 30)", self.identity)
        find = function(self.identity, "static size_t identity_dt_find(")
        self.assertIn("identity_dt_node_ok(p, node, lim)", find)
        self.assertIn("Two candidates", find)
        self.assertIn("APPLE_IDENTITY_FDT_CAP", function(self.identity, "static bool identity_dt_node_ok("))

    def test_type6_offsets_cite_the_native_mapping(self):
        attest = function(self.identity, "static void identity_swpka_attest(")
        self.assertIn("input.attested_flags = ldl_le_p(body + 9);", attest)
        self.assertIn("0x10000A8E4-A944", attest)
        doc = text(ROOT / "docs" / "identity-swpka.md")
        self.assertIn("| 9 | u32LE | Attested-key flags, also digest flags |", doc)
        self.assertIn("| 13 | u32LE | Signing-key secondary selector |", doc)


class TestCfgPatchSource(SourceTestCase):
    def test_gate_needs_identity_and_all_four_variables(self):
        gate = patch_added_function("static bool vmapple_cfg_external_identity(void)")
        self.assertIn('object_property_get_bool(machine, "identity", NULL)', gate)
        for var in ("CERT_CHAIN", "PUBLIC_KEY", "TRUST_ROOT", "SIGNER"):
            self.assertIn(f'"OMVM_IDENTITY_{var}"', gate)
        self.assertIn("if (!value || !*value) {", gate)
        load = patch_added_function("static bool vmapple_cfg_load_host_identity(")
        self.assertIn("if (!vmapple_cfg_external_identity()) {", load)

    def test_host_build_is_stable(self):
        self.assertNotIn("uname(", self.cfg)
        self.assertNotIn("utsname", self.cfg)
        self.assertIn('"OMVM_IDENTITY_HOST_BUILD"', self.cfg)
        self.assertIn('#define VMAPPLE_CFG_HOST_BUILD_DEFAULT "26B123"', self.cfg)
        self.assertIn('#define IDENTITY_HOST_BUILD_DEFAULT "26B123"', text(IDENTITY_C))

    def test_mlb_override_warns(self):
        load = patch_added_function("static bool vmapple_cfg_load_host_identity(")
        self.assertIn("if (cfg->mlb[0]) {\n        warn_report(", load)


@unittest.skipUnless(CC, "no C compiler: $CC is unset and none of cc, gcc, clang is on PATH; "
                         "the compiled behaviour tests did not run")
class TestPureFunctions(unittest.TestCase):
    """Compiles the pure functions out of the published sources and runs them."""

    def build_and_run(self, source):
        with tempfile.TemporaryDirectory() as tmp:
            c, exe = Path(tmp) / "t.c", Path(tmp) / "t"
            c.write_text(source, encoding="utf-8")
            built = subprocess.run(CC + CFLAGS + ["-o", str(exe), str(c)],
                                   capture_output=True, text=True)
            self.assertEqual(built.returncode, 0, built.stderr)
            ran = subprocess.run([str(exe)], capture_output=True, text=True, timeout=30)
            self.assertEqual(ran.returncode, 0, ran.stderr)
            return ran.stdout.splitlines()

    def test_mailbox_length_rules(self):
        defines = "\n".join(l for l in text(MAILBOX_C).splitlines()
                            if re.match(r"#define (REG_|MAILBOX_)\w+\s", l))
        src = LE_HELPERS + defines + "\n" + marked(MAILBOX_C, "mailbox_decide") + r"""
int main(void)
{
    static const struct { uint16_t ver; uint32_t id; uint64_t buf, len; uint32_t key; } c[] = {
        { 1, 1, 0x10000, 0x1000, 20 },          /* normal */
        { 1, 1, 0x10000, 20, 20 },              /* exact */
        { 1, 1, 0x10000, 19, 20 },              /* short */
        { 1, 1, 0x10000, 0, 20 },               /* zero */
        { 1, 1, 0x10000, 0x100000000ULL, 20 },  /* past 32 bits, low word 0 */
        { 1, 1, 0x10000, 0xffffffffULL, 20 },   /* largest allowed length */
        { 1, 1, 0x10000, 0x1000, 0 },           /* no key configured */
        { 1, 1, 0x10000, 0x1000, 21 },          /* key length past host_key[] */
        { 1, 1, 0, 0x1000, 20 },                /* null buffer */
        { 1, 1, 0xfffffff0ULL, 0x1000, 20 },    /* buffer ends past 4 GiB */
        { 1, 1, 0xffffffecULL, 0x1000, 20 },    /* key ends exactly at 4 GiB */
        { 1, 1, 0xffffffedULL, 0x1000, 20 },    /* key ends 1 byte past 4 GiB */
        { 1, 1, 0x100000000ULL, 0x1000, 20 },   /* buffer above 4 GiB */
        { 2, 1, 0x10000, 0x1000, 20 },          /* version */
        { 1, 7, 0x10000, 0x1000, 20 },          /* unknown register */
    };
    for (unsigned i = 0; i < sizeof(c) / sizeof(c[0]); i++) {
        uint32_t copy = 99;
        uint64_t reply = 99;
        uint32_t err = mailbox_decide(c[i].ver, c[i].id, c[i].buf, c[i].len,
                                      c[i].key, 20, &copy, &reply);
        printf("%u %u %llu\n", err, copy, (unsigned long long)reply);
    }
    return 0;
}
"""
        out = self.build_and_run(src)
        self.assertEqual(out, [
            "0 20 20", "0 20 20",
            "12 0 20", "12 0 20",
            "22 0 0", "0 20 20",
            "5 0 0", "5 0 0",
            "2 0 0", "2 0 0", "0 20 20", "2 0 0", "2 0 0",
            "1 0 0", "3 0 0",
        ])

    def identity_prelude(self):
        return (LE_HELPERS + "#define QEMU_PACKED __attribute__((packed))\n"
                + header_defines(IDENTITY_H)
                + marked(IDENTITY_C, "wire types")
                + marked(IDENTITY_C, "header_is_valid")
                + marked(IDENTITY_C, "identity_syscfg_encode"))

    def test_legacy_udid_bytes(self):
        # The ECID's little-endian bytes, repeated to 20: what both the legacy
        # identity UDID and the mailbox host key are.
        src = LE_HELPERS + header_defines(IDENTITY_H) + function(
            text(IDENTITY_H), "static inline void apple_identity_legacy_udid(") + r"""
int main(void)
{
    uint8_t u[APPLE_IDENTITY_UDID_LEN];
    apple_identity_legacy_udid(0x1122334455667788ULL, u);
    for (int i = 0; i < APPLE_IDENTITY_UDID_LEN; i++) printf("%02x", u[i]);
    printf("\n");
    return 0;
}
"""
        self.assertEqual(self.build_and_run(src), ["8877665544332211" * 2 + "88776655"])

    def test_header_is_valid_on_device_reply_shapes(self):
        src = self.identity_prelude() + r"""
static int check(uint32_t ver, uint32_t mlen, uint32_t blen, uint32_t nb, uint32_t boff, uint32_t tr)
{
    AppleIdentityHeader h = { ver, 4, 1, tr, mlen, blen, nb, boff };
    return header_is_valid(&h, 4096);
}
int main(void)
{
    printf("%d\n", check(1, 2, 0, 0, 0, 0x20 + 2));             /* handshake reply */
    printf("%d\n", check(2, 16, 20, 1, 0, 0x20 + 16 + 20));     /* 4/3 UDID reply */
    printf("%d\n", check(2, 0, 0, 0, 0, 0x20));                 /* unknown-type reply */
    printf("%d\n", check(2, 36, 100, 2, 4, 0x20 + 36 + 100));   /* tunnel reply */
    printf("%d\n", check(1, 27, 0, 0, 0, 0x20 + 2));            /* old echo: guest mlen 27 */
    printf("%d\n", check(2, 5, 0, 0, 0, 0x20));                 /* old unknown echo */
    printf("%d\n", check(3, 0, 0, 0, 0, 0x20));                 /* bad version */
    return 0;
}
"""
        self.assertEqual(self.build_and_run(src), ["1", "1", "1", "1", "0", "0", "0"])

    def test_header_is_valid_refuses_hostile_guest_requests(self):
        # header_is_valid guards every guest request: each rule, with a valid
        # twin next to the hostile value so the row fails only on that rule.
        src = self.identity_prelude() + r"""
static int check(uint32_t mlen, uint32_t blen, uint32_t nb, uint32_t boff, uint32_t tr, size_t buf_len)
{
    AppleIdentityHeader h = { 2, 4, 1, tr, mlen, blen, nb, boff };
    return header_is_valid(&h, buf_len);
}
int main(void)
{
    printf("%d\n", check(16, 10, 1, 0, 0x20 + 16 + 10, 4096));   /* one buffer record fits */
    printf("%d\n", check(16, 10, 2, 0, 0x20 + 16 + 10, 4096));   /* two records past message_len */
    printf("%d\n", check(20, 4, 1, 4, 0x20 + 20 + 4, 4096));     /* offset leaves room for one */
    printf("%d\n", check(20, 4, 1, 21, 0x20 + 20 + 4, 4096));    /* offset past message_len */
    printf("%d\n", check(0xfffffff0u, 0x20, 0, 0, 0x30, 4096));  /* lengths past 32 bits */
    printf("%d\n", check(0, 0, 0, 0, 0x20, 4096));                /* no buffers, nothing else */
    printf("%d\n", check(0, 4, 0, 0, 0x20 + 4, 4096));            /* no buffers, buffer bytes */
    printf("%d\n", check(8, 0, 0, 4, 0x20 + 8, 4096));            /* no buffers, an offset */
    printf("%d\n", check(16, 10, 1, 0, 0x20 + 16 + 10, 0x20 + 16 + 10));      /* exactly fits */
    printf("%d\n", check(16, 10, 1, 0, 0x20 + 16 + 10, 0x20 + 16 + 10 - 1));  /* one byte short */
    printf("%d\n", check(16, 10, 1, 0, 0x20 + 16 + 9, 4096));     /* transport_len one short */
    return 0;
}
"""
        self.assertEqual(self.build_and_run(src), ["1", "0", "1", "0", "0", "1", "0", "0", "1", "0", "0"])

    def test_syscfg_encoder(self):
        src = self.identity_prelude() + r"""
int main(void)
{
    uint8_t blob[APPLE_SYSCFG_MAX_BLOB], udid[APPLE_IDENTITY_UDID_LEN];
    size_t total;

    for (unsigned i = 0; i < sizeof(udid); i++) udid[i] = 0xa0 + i;
    memset(blob, 0xcc, sizeof(blob));
    total = identity_syscfg_encode(blob, sizeof(blob), udid, sizeof(udid),
                                   0x0123456789abcdefULL, APPLE_IDENTITY_MEM_SIZE);
    printf("%zu\n", total);
    for (size_t i = 0; i < sizeof(blob); i++) printf("%02x", blob[i]);
    printf("\n");
    /*
     * Refusals: the UDID entry does not fit, and the UDID entry fits but the
     * ECID one does not (one byte short), so the UDID was already written
     * when the encoder gave up. Either way [0, cap) must be zero again and
     * nothing past cap touched.
     */
    const size_t caps[] = {
        APPLE_SYSCFG_HDR_SIZE + APPLE_SYSCFG_ENTRY_SIZE + APPLE_IDENTITY_UDID_LEN - 1,
        APPLE_SYSCFG_HDR_SIZE + 2 * APPLE_SYSCFG_ENTRY_SIZE + APPLE_IDENTITY_UDID_LEN + 8 - 1,
    };
    for (unsigned c = 0; c < 2; c++) {
        int dirty = 0, past = 0;
        memset(blob, 0xcc, sizeof(blob));
        total = identity_syscfg_encode(blob, caps[c], udid, sizeof(udid), 1, 0x4000);
        for (size_t i = 0; i < caps[c]; i++) dirty |= blob[i] != 0;
        for (size_t i = caps[c]; i < sizeof(blob); i++) past |= blob[i] != 0xcc;
        printf("%zu %s %s\n", total, dirty ? "dirty" : "zeroed", past ? "overrun" : "bounded");
    }
    return 0;
}
"""
        out = self.build_and_run(src)
        self.assertEqual(len(out), 4, out[:1] + out[2:])
        hdr, ent = 0x188, 0x10
        udid = bytes(range(0xa0, 0xa0 + 20))
        ecid = (0x0123456789abcdef).to_bytes(8, "little")
        want_total = hdr + ent + 20 + ent + 8
        self.assertEqual(int(out[0]), want_total)
        blob = bytes.fromhex(out[1])
        expect = bytearray(0x1000)
        expect[0:4] = (0x53436667).to_bytes(4, "little")
        expect[4:8] = (0x17).to_bytes(4, "little")
        expect[8:12] = want_total.to_bytes(4, "little")
        expect[0x14:0x18] = (0x4000).to_bytes(4, "little")
        o = hdr
        for tag, data in ((1, udid), (2, ecid)):
            expect[o:o + 4] = tag.to_bytes(4, "little")
            expect[o + 4:o + 8] = len(data).to_bytes(4, "little")
            expect[o + ent:o + ent + len(data)] = data
            o += ent + len(data)
        self.assertEqual(blob, bytes(expect), "header, 16-byte entry headers, data at +0x10, zero tail")
        self.assertEqual(out[2], "0 zeroed bounded", "no room for the UDID entry: refused, zeroed")
        self.assertEqual(out[3], "0 zeroed bounded",
                         "UDID written, ECID does not fit: refused and the UDID wiped again")

    def test_cfg_apply_host_identity(self):
        """The contract's checks: full-input SHA-256, truncation after hashing,
        full-width serials, zero padding, malformed input without partial writes."""
        fn = patch_added_function("static bool vmapple_cfg_apply_host_identity(")
        src = SHA256_PRELUDE + fn + r"""
static void run(const char *build, size_t build_len, const char *serial, size_t serial_len)
{
    VMAppleCfg cfg;
    Error *err = NULL;
    bool ok;

    memset(&cfg, 0xaa, sizeof(cfg));
    ok = vmapple_cfg_apply_host_identity(&cfg, build, build_len,
                                         (const uint8_t *)serial, serial_len, &err);
    printf("%d %d ", ok, err != NULL);
    for (size_t i = 0; i < sizeof(cfg); i++) printf("%02x", ((uint8_t *)&cfg)[i]);
    printf("\n");
}
int main(void)
{
    run("26B123", 6, "SYNTH0001\0\0", 11);
    run("0123456789abcdef0123456789abcdef-extra-bytes", 44, "SYNTH0001", 9);
    run("26B123", 6, "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345", 32);
    run("26B123", 6, "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456", 33);
    run("26B123", 6, "SYN TH", 6);
    run("26B123", 6, "SYN\0TH", 6);
    run("26B\0" "123", 7, "SYNTH0001", 9);
    run("26B123", 6, "\0\0\0", 3);
    run("", 0, "SYNTH0001", 9);
    return 0;
}
"""
        out = self.build_and_run(src)
        self.assertEqual(len(out), 9, "one line per run() call")

        def layout(build, serial):
            digest = hashlib.sha256(build).digest()
            return (b"\xaa" * 16 + digest + serial.ljust(32, b"\0")
                    + build[:32].ljust(32, b"\0") + b"\xaa" * 16).hex()

        untouched = (b"\xaa" * (16 + 32 * 3 + 16)).hex()
        long_build = b"0123456789abcdef0123456789abcdef-extra-bytes"
        self.assertEqual(out[0], "1 0 " + layout(b"26B123", b"SYNTH0001"))
        self.assertEqual(out[1], "1 0 " + layout(long_build, b"SYNTH0001"))
        self.assertEqual(out[2], "1 0 " + layout(b"26B123", b"ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"))
        for line in out[3:]:
            self.assertEqual(line, "0 1 " + untouched, "malformed input writes nothing")


SHA256_PRELUDE = r"""
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#define MIN(a, b) ((a) < (b) ? (a) : (b))
typedef size_t gsize;
typedef struct Error { int set; } Error;
static Error the_error;
#define error_setg(errp, ...) (*(errp) = &the_error)
typedef struct VMAppleCfg {
    uint8_t before[16];
    uint8_t host_build_digest[32];
    char host_serial[32];
    char host_build[32];
    uint8_t after[16];
} VMAppleCfg;
/* Minimal SHA-256 standing in for GLib's GChecksum. */
typedef struct GChecksum { uint32_t h[8]; uint8_t buf[64]; uint64_t len; } GChecksum;
#define G_CHECKSUM_SHA256 0
#define g_autoptr(T) T *
static const uint32_t K[64] = {
    0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2};
#define ROR(x, n) (((x) >> (n)) | ((x) << (32 - (n))))
static void sha_block(GChecksum *c, const uint8_t *p)
{
    uint32_t w[64], a, b, d, e, f, g, h, cc, t1, t2;
    for (int i = 0; i < 16; i++) w[i] = (uint32_t)p[4*i] << 24 | p[4*i+1] << 16 | p[4*i+2] << 8 | p[4*i+3];
    for (int i = 16; i < 64; i++)
        w[i] = (ROR(w[i-2],17) ^ ROR(w[i-2],19) ^ (w[i-2] >> 10)) + w[i-7] +
               (ROR(w[i-15],7) ^ ROR(w[i-15],18) ^ (w[i-15] >> 3)) + w[i-16];
    a = c->h[0]; b = c->h[1]; cc = c->h[2]; d = c->h[3]; e = c->h[4]; f = c->h[5]; g = c->h[6]; h = c->h[7];
    for (int i = 0; i < 64; i++) {
        t1 = h + (ROR(e,6) ^ ROR(e,11) ^ ROR(e,25)) + ((e & f) ^ (~e & g)) + K[i] + w[i];
        t2 = (ROR(a,2) ^ ROR(a,13) ^ ROR(a,22)) + ((a & b) ^ (a & cc) ^ (b & cc));
        h = g; g = f; f = e; e = d + t1; d = cc; cc = b; b = a; a = t1 + t2;
    }
    c->h[0] += a; c->h[1] += b; c->h[2] += cc; c->h[3] += d; c->h[4] += e; c->h[5] += f; c->h[6] += g; c->h[7] += h;
}
static GChecksum the_hash;
static GChecksum *g_checksum_new(int type)
{
    static const uint32_t iv[8] = {0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,
                                   0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19};
    (void)type;
    memset(&the_hash, 0, sizeof(the_hash));
    memcpy(the_hash.h, iv, sizeof(iv));
    return &the_hash;
}
static void g_checksum_update(GChecksum *c, const uint8_t *p, size_t n)
{
    for (size_t i = 0; i < n; i++) {
        c->buf[c->len++ % 64] = p[i];
        if (c->len % 64 == 0) sha_block(c, c->buf);
    }
}
static void g_checksum_get_digest(GChecksum *c, uint8_t *out, gsize *len)
{
    uint64_t bits = c->len * 8;
    uint8_t pad = 0x80, zero = 0, lenb[8];
    g_checksum_update(c, &pad, 1);
    while (c->len % 64 != 56) g_checksum_update(c, &zero, 1);
    for (int i = 0; i < 8; i++) lenb[i] = bits >> (56 - 8 * i);
    g_checksum_update(c, lenb, 8);
    for (int i = 0; i < 8; i++) for (int j = 0; j < 4; j++) out[4*i+j] = c->h[i] >> (24 - 8 * j);
    *len = 32;
}
"""


class TestReadme(unittest.TestCase):
    def test_new_switch_and_known_items_documented(self):
        readme = " ".join(text(README).split())
        self.assertIn("`OMVM_IDENTITY_HOST_BUILD`", readme)
        self.assertIn("never to stderr", readme)
        self.assertIn("host tag and the 20-byte SWPKA host marker are literals", readme)



def gnutls_flags():
    """Compiler and linker flags for the system GnuTLS, or None."""
    pc = shutil.which("pkg-config")
    if pc:
        r = subprocess.run([pc, "--cflags", "--libs", "gnutls"], capture_output=True, text=True)
        if r.returncode == 0:
            return shlex.split(r.stdout)
    for prefix in ("/opt/homebrew/opt/gnutls", "/usr/local/opt/gnutls"):
        if (Path(prefix) / "include" / "gnutls" / "gnutls.h").exists():
            return [f"-I{prefix}/include", f"-L{prefix}/lib", f"-Wl,-rpath,{prefix}/lib", "-lgnutls"]
    return None


GNUTLS = gnutls_flags()


def swpka_scalar(context, p384):
    """identity_swpka_derive_key's scalar, reimplemented from its comments:
    HMAC-DRBG (SHA-256) instantiated with entropy=context, empty nonce and the
    10-byte personalization "drbg seed\0", output read little-endian, the
    curve order subtracted at most once."""
    import hmac
    length = 48 if p384 else 32
    order = int("ffffffffffffffffffffffffffffffffffffffffffffffffc7634d81f4372ddf"
                "581a0db248b0a77aecec196accc52973", 16) if p384 else \
        int("ffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551", 16)
    key, value = bytes(32), b"\x01" * 32
    for separator in (0, 1):
        key = hmac.new(key, value + bytes([separator]) + context + b"drbg seed\0", "sha256").digest()
        value = hmac.new(key, value, "sha256").digest()
    entropy = b""
    while len(entropy) < length:
        value = hmac.new(key, value, "sha256").digest()
        entropy += value
    scalar = int.from_bytes(entropy[:length], "little")
    return scalar - order if scalar >= order else scalar


@unittest.skipUnless(CC and GNUTLS, "needs a C compiler and GnuTLS development files (pkg-config gnutls)")
class TestSwpkaDeriveKey(unittest.TestCase):
    """identity_swpka_derive_key, compiled out of apple-identity.c and linked
    against the system GnuTLS. On a GnuTLS older than 3.8.13 it must fail
    closed (-11) instead of crashing in gnutls_x509_privkey_import_ecc_raw with
    NULL x/y; on a newer one the key must be the scalar its comments describe."""

    CONTEXTS = (bytes(range(32)), b"\x01" * 32)

    def run_harness(self):
        identity = text(IDENTITY_C)
        define = re.search(r"^#define IDENTITY_GNUTLS_NULL_XY_MIN .*$", identity, re.M).group(0)
        body = function(identity, "static int identity_swpka_derive_key(")
        src = r"""
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <gnutls/gnutls.h>
#include <gnutls/crypto.h>
#include <gnutls/x509.h>
#define MIN(a, b) ((a) < (b) ? (a) : (b))
static int g_ascii_xdigit_value(char c)
{
    return c >= '0' && c <= '9' ? c - '0' : c >= 'a' && c <= 'f' ? c - 'a' + 10
         : c >= 'A' && c <= 'F' ? c - 'A' + 10 : -1;
}
""" + define + "\n" + body + r"""
static void hex(const gnutls_datum_t *d, size_t want)
{
    /* GnuTLS may prepend a zero byte or drop leading zeros: print want bytes. */
    size_t skip = d->size > want ? d->size - want : 0;
    for (size_t i = d->size; i < want; i++) printf("00");
    for (size_t i = skip; i < d->size; i++) printf("%02x", d->data[i]);
}
int main(void)
{
    static const uint32_t flags[2] = { 0, 0x4000 };
    uint8_t contexts[2][32];
    printf("new %d\n", gnutls_check_version(IDENTITY_GNUTLS_NULL_XY_MIN) != NULL);
    for (int i = 0; i < 32; i++) { contexts[0][i] = i; contexts[1][i] = 1; }
    for (int c = 0; c < 2; c++) {
        for (int f = 0; f < 2; f++) {
            gnutls_x509_privkey_t key = NULL;
            gnutls_ecc_curve_t curve;
            gnutls_datum_t x = { 0 }, y = { 0 }, k = { 0 };
            size_t len = flags[f] ? 48 : 32;
            int status = identity_swpka_derive_key(contexts[c], flags[f], &key);
            printf("%d %d %d ", c, f, status);
            if (status == 0) {
                if (gnutls_x509_privkey_export_ecc_raw(key, &curve, &x, &y, &k) < 0) return 2;
                hex(&k, len); printf(" "); hex(&x, len); printf(" "); hex(&y, len);
                gnutls_free(x.data); gnutls_free(y.data); gnutls_free(k.data);
                gnutls_x509_privkey_deinit(key);
            } else if (key) {
                return 3;
            }
            printf("\n");
        }
    }
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            c, exe = Path(tmp) / "t.c", Path(tmp) / "t"
            c.write_text(src, encoding="utf-8")
            built = subprocess.run(CC + CFLAGS + ["-o", str(exe), str(c)] + GNUTLS,
                                   capture_output=True, text=True)
            self.assertEqual(built.returncode, 0, built.stderr)
            ran = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
            # A crash (the GnuTLS < 3.8.13 NULL x/y path) is a negative code.
            self.assertEqual(ran.returncode, 0, f"harness exited {ran.returncode}: {ran.stderr}")
            return ran.stdout.splitlines()

    def test_derive_key_fails_closed_or_matches_its_scalar(self):
        lines = self.run_harness()
        new = lines[0] == "new 1"
        rows = [l.split() for l in lines[1:]]
        self.assertEqual(len(rows), 4)
        for row in rows:
            c, f, status = int(row[0]), int(row[1]), int(row[2])
            with self.subTest(context=c, p384=bool(f)):
                if not new:
                    self.assertEqual(status, -11, "an old GnuTLS must be refused, not called")
                    continue
                self.assertEqual(status, 0)
                k, x, y = row[3:6]
                scalar = swpka_scalar(self.CONTEXTS[c], bool(f))
                self.assertEqual(int(k, 16), scalar)
                try:
                    from cryptography.hazmat.primitives.asymmetric import ec
                except ImportError:
                    continue
                pub = ec.derive_private_key(scalar, ec.SECP384R1() if f else ec.SECP256R1()).public_key()
                numbers = pub.public_numbers()
                self.assertEqual((int(x, 16), int(y, 16)), (numbers.x, numbers.y))


if __name__ == "__main__":
    unittest.main()
