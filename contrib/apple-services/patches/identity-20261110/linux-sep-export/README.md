# Linux SEP public attestation export

This patch applies to linux-aurora `integration/aurora-7.3` at
`13297cb490f2f46f67ad17c74886578ffd456371`, which already carries the whole
SEP driver stack; no other SEP patch is needed beneath it.
`baseline-sha256.json` records the base's bytes of the five files the patch
modifies (it also creates `tools/aurora-sep/aurora-sep-export-attestation`,
mode 100755, and `tools/aurora-sep/tests/test_export_attestation.py`). Check
every input hash from the kernel source root, then `git apply --check` and
`git apply` there:

```sh
python3 -c 'import json, sys; [print(f"{v}  {k}") for k, v in json.load(open(sys.argv[1])).items()]' \
  /path/to/linux-sep-export/baseline-sha256.json | sha256sum -c -
```

The patch is `git diff 13297cb490f2f46f67ad17c74886578ffd456371
a0e14f3750e9cf1c563eb3e16d5d4a75d570dba8`: the base above to the head of the
packager's linux-aurora branch `feat/apple-sep-attestation` (two commits, the
driver change and the userspace tool). That source commit is local and
unpublished, so it cannot be fetched from the recorded repository; the public
base plus this patch reproduces its bytes for all seven files, which
[`../../../prerequisites/provenance.json`](../../../prerequisites/provenance.json)
records under `linux_sep_export`.

It adds two CAP_SYS_ADMIN-only, bounded ioctls, numbered after
`SEP_BIO_REQUIRE_PASSWORD` (`0x10`) under magic `0xB1`:

- `SEP_BIO_EXPORT_ATTESTATION` (`0x11`, `_IOR`, `0x9050b111`, 4176 bytes):
  the enclave's committed UIK `(2,2)` attestation DER of the machine ref-key
  the driver has loaded, and that key's 65-byte public point. The export
  never creates, loads, replaces or persists a key: without a loaded machine
  ref-key it returns `ENOKEY`. Touch ID activation (the first open of
  `/dev/sep-bio` in a boot) loads the key file or creates the key. IPC framing
  and the operation's status/blob framing are removed; an encrypted DER is
  preserved. The reply must be one complete DER SEQUENCE of at most 4096
  bytes (`EOVERFLOW` past that).
- `SEP_BIO_SYSTEM_PUBLIC_KEY` (`0x12`, `_IOWR`, `0xd010b112`, 4112 bytes):
  only SIK `(1,1)` or committed UIK `(2,2)`, returning verbatim opaque `oskgp`
  public data. Its request uses system keybag `-1`, without loading or
  unlocking an Identity bag, in the profile's operation envelope (3 on the
  Sepos 13 key store, 2 on Variant5). The request must be version 1 with
  `key_len` 0 and an all-zero `data` area (`EINVAL` otherwise).

Both work on every Mac the SEP driver binds to; there is no board gate. The
enclave decides which keys it attests: a refusal is `EIO`, logged with its
status. The base kernel creates the machine ref-key without an attestation
ACL, and whether the enclave attests such a key is unverified; where it
refuses, the export returns `EIO`. Both wait out a system suspend. The export
takes the Catacomb writer lock with a try-lock, so it returns `EBUSY` while an
enrol, a verify or a fingerprint deletion is running. It loads and unlocks the
identity key bag as a trusted-key unseal does; a missing bag or a key store
that did not come up is `ENODEV` or `ETIMEDOUT`.

Both initialise every returned byte. The large output structs fix ABI sizes
only; each handler builds the whole reply (the 80/16-byte header, the payload
and zero fill up to 4176/4112 bytes) in one heap buffer and copies it out with
a single write, so no 4 KiB output buffer is allocated on the kernel stack. No
payload is logged.

Userspace command, once the matching module is loaded and Touch ID is
activated this boot (the driver's `diag/touchid` reads `ready` or
`not-ready`; the tool refuses to be the first opener), with `fprintd`
stopped (`/dev/sep-bio` takes one opener, otherwise `EBUSY`):

```sh
sudo systemctl stop fprintd
sudo python3 tools/aurora-sep/aurora-sep-export-attestation \
  --include-system-public-keys --output-dir /tmp/sep-host-reference
```

The new directory must not exist. It is mode 0700, with mode-0600
`attestation.der`, `public-key.x963`, `SIKPub.bin`, `UIKPub.bin`, and
`metadata.json`; a partial bundle is removed on failure. The tool does not
request certificate issuance or export a private key. It preserves opaque
public-data encodings. `tools/aurora-sep/README.md` (in the patch) lists every
error.

## Integration limits

Not yet done for this revision: a kernel build, the KUnit tests
(`apple_sep_bio_reply`, `apple_sep_refkey_der`) and a live export on any
Mac. The tool's 36 userspace tests pass on Linux. Validate the ABI
sizes/offsets/numbers, userspace parser and file boundaries, and the exact
target kernel build before activation. The `oskgp` getter expects standard
SKS success-status/blob framing and fails closed if a reply differs. Verify
that framing before using exported files as RKProperties.

Do not hot-reload an attached SEP. This integration requires a matched build
and a controlled full host reboot for module replacement. Building a candidate
does not activate it. Never replace a machine reference key or alter identity
state to make a diagnostic pass. Exported machine data belongs outside source
control even when it contains public-key material.
