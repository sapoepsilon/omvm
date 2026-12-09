# Experimental QEMU identity and FairPlay sources

These GPL-2.0-or-later snapshots extend the VMApple device model. They are
research source for local integration, not an upstream QEMU submission.

- `apple-identity.c` and `.h`: identity exchange and explicit provider boundary.
- `dma-mailbox.c` and `.h`: mailbox transport.
- `vmapple.c`: machine integration snapshot; preserve existing QEMU licensing.
- `cfg-host-identity.patch`: host build/serial register population; see
  [the register contract](hostcfg-contract.md) for its required baseline.
- `qemu-aes-command-context.patch`: AES command-context corrections behind the
  `apple-aes` property `x-command-context` (default off, so cipher output stays
  upstream's). Partly unverified: see its header and "Review status" below.
- `apple-fairplay.c`: OFP1/OFP2 queue-0/queue-3 socket transport. The
  prerequisite builds it under `CONFIG_VMAPPLE_FAIRPLAY` and `dma-mailbox.c`
  under `CONFIG_VMAPPLE_DMA_MAILBOX`; `VMAPPLE` implies both, so a
  `--without-default-devices` build can leave them out.
- `virtio-qmp-backend-features.patch`: initialize required QMP backend
  features. A backport of upstream QEMU commit `b501f21312d8`; drop it once
  the base contains that commit.
- `linux-sep-export/`: incremental kernel/public-attestation export patch.

The FairPlay frontend and QMP patch were checked against the QEMU Reims fork
at `760d1d0d29b07341409825eb55e760a52fd7d58f`. The earlier register changes and build wiring are preserved in
[the prerequisite directory](../../prerequisites/README.md), together with the
public patch series that reconstructs that local integration revision. Follow
its destination mapping and patch order rather than copying into an unrelated
QEMU checkout.

For the Linux FairPlay adapter, apply
`../standalone-fairplay/qemu-ofr2-completion.patch` to the frontend as well.
The original OFR1 frontend is also preserved for the historical macOS relay.
The identity source and the mailbox retain experimental `ID*` diagnostics.
They are written only to the `OMVM_IDENTITY_TRACE` file, never to stderr, so a
guest cannot grow the QEMU/libvirt log; keep that file and any private identity
material outside public logs and repositories.

## Runtime switches

These environment variables are read by QEMU, not machine properties:

| Variable | Effect |
| --- | --- |
| `OMVM_MAILBOX=1` | Maps the AVP config DMA mailbox. Only the value `1` enables it. |
| `ID_SELFDESC`, `ID_S3` | 4/4 and 4/6 reply shapes the guest decodes; omvm's apple-services tier sets both. |
| `OMVM_IDENTITY_CERT_CHAIN`, `_PUBLIC_KEY`, `_TRUST_ROOT`, `_SIGNER` | External identity provider; all four or none. With `identity=on` and all four non-empty, the patched `cfg.c` also fills the host build/serial registers. |
| `OMVM_IDENTITY_HOST_BUILD` | Optional host build label (1..64 printable ASCII bytes) for the identity archive's `BuildVersion` and the cfg host-build registers. Default `26B123`; never the host kernel release. |
| `OMVM_IDENTITY_KEY` | Legacy mode only: persist the host key at this path and the CA key at `PATH.ca`, both created 0600 and never replaced. An existing unreadable or unparsable key stops the VM instead of rotating its identity. |
| `OMVM_IDENTITY_FDT` | Opt-in device-tree UDID poll: at most 1 GiB from 0x70000000 per tick, and it writes only into a single, fully validated node. |
| `OMVM_IDENTITY_TRACE=PATH` | Opt-in wire trace and every `ID*`/`IDMAIL*` diagnostic (request bodies, tunnel replies, identity blob). Opened `O_NOFOLLOW`, created 0600. No default path; nothing is logged without it. |

omvm also sets `ID_BLEN64` and `ID_BO4`; this source does not read them. The
former `ID_NB0`, `ID_TRSHORT` and `ID_PAD` experiments emitted headers the
device's own validator rejects and were removed, as were the `/tmp` toggle
files, the fixed `/tmp` trace and `ID_DUMPCERT`.

Related build-dependent checks: the machine property `identity=on` is refused
with an error when QEMU was built without GnuTLS (no identity device), and
`OMVM_MAILBOX=1` stops machine init with an error when the mailbox device
was left out. `-global apple-aes.x-command-context=on` turns on the AES
command-context corrections; omvm does not set it.

## Review status

Changes from a source audit, checked by compiling all five C files and the AES
patch with `-Werror` in the reconstructed tree (no guest was booted):

- Guest-controlled `messageLen` no longer reads past a host stack buffer in
  4/4 and 4/6 replies; bodies past the iovec table are zero-filled and the
  length is capped. Short receive buffers get a zero-length completion
  instead of a truncated reply. Tunnel request scans are size-capped.
- The device-tree poll scans only the RAM mapped at 0x70000000.
- Legacy certificate keys are 0600 and fail closed; CA objects no longer
  leak; a failed certificate build fails device realize.
- One kick drains every queued request; the PCI proxy keeps virtio-pci's
  unrealize.

Second audit (2026-12-08, sections s07 and s09), compiled with `-Werror` and
with `-Wall -Wextra` against the reconstructed tree (no guest was booted):

- SysCfg entries are a 16-byte header then the data, as `shSize` always
  counted; the blob is zeroed first so no host stack reaches the BAR, and
  `shMaxSize` is the 0x4000 BAR instead of 0x10000.
- The mailbox reads and writes the 64-bit length, answers a short or zero
  length with error 0xc and the needed length instead of a truncated key,
  refuses lengths past 32 bits, only DMAs into guest RAM, accepts only
  8-byte register accesses and has no constant fallback key: a request
  fails until the machine sets one.
- A second handshake or a protocol version other than 1 is refused;
  handshake and unknown-type replies carry a `messageLen` that matches
  their `transportLen`.
- The guest's 4/3 ECID must equal the configured `ecid` or the guest
  parameters stay invalid (fail closed). ChipID has no configured value.
- An external chain that cannot fit the 8 KiB identity replies is refused
  at realize. The legacy CA key is set before its key id is read, so SKI and
  AKI are emitted. The no-op QOM `built-in` property was removed.
- The cfg host-identity registers need `identity=on` and all four provider
  variables, and the host build no longer comes from `uname`.

Round 6 (2026-12-09, sections s07 and s14), compiled with `-Werror` and with
`-Wall -Wextra` against the reconstructed tree, with this directory's
`apple-identity.h` and `dma-mailbox.h` taking precedence over the tree's own
copies (`-iquote`; no guest was booted):

- GnuTLS: the software-key (SWPKA) derivation passes NULL x/y to
  `gnutls_x509_privkey_import_ecc_raw()`, which derives the public point only
  from GnuTLS 3.8.13 on; 3.8.12 and older dereference the NULL pointers and
  crash QEMU (reproduced with 3.8.3). The running library is checked: older
  ones refuse those requests (getpub, sign, attest fail) instead of crashing,
  and realize warns in external mode. Use GnuTLS 3.8.13 or newer.
- `uuid=` left at 0 with `OMVM_MAILBOX=1` no longer gives every such VM the
  same 20 zero bytes as its host key: the key stays unset, so mailbox requests
  fail, and machine init warns. The legacy UDID and the mailbox host key share
  one helper, `apple_identity_legacy_udid()` in `apple-identity.h`.
- A zero `ecid` in external mode is warned about at realize (every guest's
  4/3 ECID is refused then).
- The opt-in `OMVM_IDENTITY_FDT` poll starts over on a device reset, so the
  device tree a guest reboot rebuilds is patched too.
- The identity device is unmigratable: savevm and migration are refused
  instead of losing held requests, the protocol version and the guest
  parameters.
- A failure in the PCI proxy's realize after the virtio device was realized
  unrealizes that device again.

Checked and left as they are: the legacy-mode device-tree UDID string is the
hex of the legacy UDID's own bytes (`%08X-%016llX` over the same 20 bytes the
4/3 reply returns), not ChipID-ECID, and it is opt-in; the 4/6 reply without
`ID_S3` (see below); `vmapple_read_current_xreg()` is declared in the base
fork's `include/hw/vmapple/vmapple.h` (`patches/graphics/qemu/0001`); and
`gfx-device` defaults to `apple-gfx-mmio`, which the Linux fork has
(`patches/graphics/qemu/0003` patches it) and which every omvm VM uses.

Known items, not changed without a capture or guest run: the 24-byte SIKA
host tag and the 20-byte SWPKA host marker are literals from the native
plugin of build 26B123 (addresses in `apple-identity.c` and
`docs/identity-swpka.md`), not per-host values, but other
Virtualization.framework builds are unverified. The type-6 offsets (+9
attested flags, +13 signing secondary) follow that build's native parser.

Deliberately unchanged because they define what a guest sees and need a guest
run to change: the mailbox host key stays the ECID-derived legacy UDID even
with an external provider, whose identity device reports SHA-256 of the
provider key (see the comment in `create_cfg()`); the SIKA last-32-byte
digest normalization (native-matching); the 20-byte SWPKA host marker (see
known items above); the fixed `26B123` build label in the legacy certificate; and the legacy 4/6 reply
that mirrors the request's `numBuffers` without ID_S3. The AES patch's
corrections are off unless `x-command-context=on`, which keeps upstream's
cipher output; with the property on only the 256-bit/IV-context-0 path has
boot evidence (from an earlier revision), and the other branches are
unverified.
