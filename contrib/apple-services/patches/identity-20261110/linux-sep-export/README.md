# Linux SEP public attestation export

This incremental patch requires the Linux SEP prerequisite.
`baseline-sha256.json` records the exact required input files. Apply
`../../../prerequisites/linux-sep-prerequisites.patch` to the pinned kernel
base first; the prerequisite README records the exact revision. The patch
has no `index` lines, so `git apply --check` does not catch a wrong base:
check every input hash first, from the kernel source root after the
prerequisite, then `git apply --check` and `git apply` there:

```sh
python3 -c 'import json, sys; [print(f"{v}  {k}") for k, v in json.load(open(sys.argv[1])).items()]' \
  /path/to/linux-sep-export/baseline-sha256.json | sha256sum -c -
```

Like the prerequisite, it is generated from linux-aurora's `source_commit`
(recorded in `../../../prerequisites/provenance.json`), so after both patches
`bio.rs`, `sbio.rs`, `refkey.rs`, `include/uapi/linux/apple-sep.h` and the
`tools/aurora-sep` files are that commit's bytes. It carries the kernel's
machine ref-key work with the export (load an existing key file before the
rejected-key latch, `EAGAIN` while `/var/lib` is not ready, the latch and
`odel`, the ref-key session mutex, atomic `O_TMPFILE`-and-link key-file
publication that never replaces a file, `ENOKEY` for a missing key file only, the
13.5 identity-session unlock for `SEP_BIO_ATTEST`), because `refkey.rs`
interleaves the two. The store helpers it calls (`sep_store_dir_ready()`,
`sep_store_publish()`) are in the prerequisite's `store_shim.c`.

It adds two CAP_SYS_ADMIN-only, bounded ioctls:

- `SEP_BIO_EXPORT_ATTESTATION` (`0x9050b10c`, 4176 bytes): committed UIK `(2,2)`
  attestation DER and the same target machine ref-key's 65-byte public point.
  An existing persisted reference can be loaded read-only if the cache is empty;
  the code never creates, replaces, commits, or persists a key. IPC framing and
  the operation's status/blob framing are removed. Encrypted DER is preserved.
- `SEP_BIO_SYSTEM_PUBLIC_KEY` (`0xd010b10d`, 4112 bytes): only SIK `(1,1)` or
  committed UIK `(2,2)`, returning verbatim opaque `oskgp` public data. Its request uses system
  keybag `-1`, without loading/unlocking an Identity bag. The existing
  profile-specific operation envelope (3 on Sepos13, 2 on Variant5) is retained;
  native userspace does not establish that kernel-side envelope field. Its
  input `data` area must be all zero (`EINVAL` otherwise).

Both return `EOPNOTSUPP` on every board but the 14-inch M1 Max MacBook Pro
(J314c), before any exchange with the enclave, and wait out a system
suspend. `SEP_BIO_EXPORT_ATTESTATION` returns `ENOKEY` when the ref-key file
or the persisted identity keybag is missing; any other failure to open the
ref-key file is returned as it is. A persisted reference is used only when it
names a 65-byte uncompressed point.

Both initialise every returned byte. Large output structs fix ABI sizes only;
each handler builds the whole reply (the 80/16-byte header, the payload and
zero fill up to 4176/4112 bytes) in one heap buffer and copies it out with a
single write, so no 4 KiB output buffer is allocated on the kernel stack. The
attested key reference and its public point are copied together under the cache lock and
checked against the reference's embedded point. No payload is logged.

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
`metadata.json`. The tool does not request certificate issuance or export a
private key. It preserves opaque public-data encodings.

## Integration limits

Validate the ABI sizes/offsets/numbers, userspace parser and file boundaries,
and the exact target kernel build before activation. The `oskgp` getter expects
standard SKS success-status/blob framing and fails closed if a reply differs.
Verify that framing before using exported files as RKProperties.

Do not hot-reload an attached SEP. This integration requires a matched build
and a controlled full host reboot for module replacement. Building a candidate
does not activate it. Never replace a machine reference key or alter identity
state to make a diagnostic pass. Exported machine data belongs outside source
control even when it contains public-key material.

## Review notes (2026-12-09)

An audit of this patch's `refkey.rs`/`sbio.rs` changes raised the points
below. Each was checked against linux-aurora `392bb3fa` (the bytes this patch
reproduces, so the patch itself is unchanged); file:line references are at
that commit.

- **`SEP_BIO_ATTEST` holds no `catacomb_writer`.** Its sign recovers, unlocks
  and unloads the identity keybag under the ref-key session mutex
  (`refkey_session`, `refkey.rs:801`), which also serialises the export,
  trusted-key unseal and key creation, so none of those interleave.
  `catacomb_writer` serialises Catacomb saves (`sep.rs:777-781`); enrol and
  verify use the designated identity session, not a recovered handle, and the
  sign unloads only the handle it recovered, as activation does
  (`sbio.rs:3725`). The kernel commit keeps `catacomb_writer` out of the
  shared ref-key paths because a trusted-key unseal would otherwise wait on an
  enrol capture waiting for a finger; that reason does not cover the ioctl,
  which could refuse with `EBUSY` (`try_lock`) as the export does. It is an
  open point, not a settled one: on the 13.5 key store the sign also unlocks
  the designated identity session enrol and verify use
  (`refkey.rs:822`), and an attest during an enrol or verify has not been run
  on hardware. What limits it today: `/dev/sep-bio` is mode 0600 and
  single-opener (`bio.rs:24`, `bio.rs:1138-1141`), so only the process holding
  that descriptor can overlap its own capture. Don't issue `SEP_BIO_ATTEST`
  while an enrol or verify on the same descriptor is running.
- **`capture_begin`/`capture_end` nest.** `captures_running` is a counter
  (`Atomic<u32>`, `fetch_add`/`fetch_sub`, `sep.rs:771`, `sbio.rs:3250-3256`),
  so an ioctl's `capture_end` never clears an enrol's or verify's count, and a
  suspend waits for both (`sleep_prepare`, at most 6 s).
- **No self-deadlock.** `refkey_seal_trusted` and `refkey_attest_sign` are
  called only from the trusted-key callbacks and `bio_attest`, never with
  `refkey_session` held; the creation round trip uses private helpers that
  take no lock (`refkey.rs:571-584`).
- **Variant5 sign.** That branch ignores a failed health check or lock-state
  change (`refkey.rs:813-821`); the "fails closed" comment above it holds for
  the 13.5 key store branch only. A sign on a still-locked bag is expected to
  be refused by the enclave and returns `EIO`; it cannot return a wrong
  result. Key creation and unseal behave the same way.
- **13.5 key store sign fails closed on every such board, not only J314c.**
  On the 13.5 key store (J313, J316s and the other T6000/T6001 boards, J314c,
  T6020 on 13.5) `osgn` goes to the designated identity session, never to the
  recovered bag (`sks_req_refkey`, `refkey.rs:440-451`, unchanged from the
  base). The lock-state change the base sent to the recovered bag therefore
  never reached the session that signs; a sign only worked when an earlier
  operation had left that session unlocked. `SEP_BIO_ATTEST` now unlocks the
  session with `sks_prepare_identity_refkey` and returns `EIO` when that fails
  (`refkey.rs:822-826`). That is the rule key creation (`refkey.rs:532-533`)
  and trusted-key unseal (`refkey.rs:731-733`) already apply on those boards
  in the base, so a machine ref-key on them exists only if that preparation
  succeeded when it was made. It is not J314c-gated because nothing it sends
  is new to those boards; the J314c gate covers the `oska`/`oskgp` requests,
  which have run only there. A standalone attest sign on this path has not
  been run on hardware; the creation round trip signs after the same
  preparation.
- **`SEP_BIO_ATTEST` without `CAP_SYS_ADMIN`.** It never creates a key, so it
  cannot reach `sks_recover` before the key store is up: a descriptor exists
  only after activation, which needs the key store (`sbio.rs:1351-1378`,
  `1438-1474`). Activation (the first open) and trusted-key seal/unseal create
  a missing key with no capability check; the `CAP_SYS_ADMIN` test only governs
  creation from this ioctl, and the ACL always comes from `refkey_attest_acl`,
  not from the caller.
- **Errors.** An enclave refusal of a sign is `EIO`, logged once per boot: its
  status does not name the cause. `EBUSY` from the export also means another
  export is running (two threads sharing the one descriptor), besides an
  enrol, a verify or a deletion.
- **The tool's "not the first opener" check.** `diag/touchid` reads `ready` or
  `not-ready` only after Touch ID activation succeeded in the driver, so on a
  fresh boot the tool's check means activation (and with it any ref-key
  creation) already happened. The kernel commit also resets that state when
  the driver binds again; that `diag_shim.c` change is not in either patch
  here. On a tree built from the base plus these two patches, a driver that
  was unbound and bound again (or a module reload) can keep the old
  `ready`/`not-ready` value, and the tool's open would then be the one that
  activates Touch ID. Run the tool only on a driver bound once since boot,
  which is also what "Do not hot-reload an attached SEP" above requires.
- **Tests.** The ioctl reply layouts and the 4096-byte `EOVERFLOW` bound have
  KUnit tests (`bio.rs:1167-1240`); enclave reply parsing, the point/reference
  check and the Variant5 versus envelope-3 request choice do not yet.
