# Identity source prerequisites

These patches supply the missing development source beneath the incremental
identity/export patches. They change source only. They contain no machine data,
runtime configuration, compiled objects or activation commands.

## Linux SEP

Start with [`omacom/linux-aurora`](https://github.com/omacom/linux-aurora)
commit `b798f2b0c767e3d780896cff2f57e19e412bf954`. In that checkout, apply:

1. `linux-sep-prerequisites.patch` from this directory.
2. `../patches/identity-20261110/linux-sep-export/export-attestation.patch`.

Use `git apply --check` before each `git apply`. Between the two patches, the
five files in `../patches/identity-20261110/linux-sep-export/baseline-sha256.json`
must match that manifest (they are still the base's bytes). The combined
result reproduces the 17 relevant source/tool files recorded in
[provenance.json](provenance.json).

Both patches are generated from the kernel, not maintained by hand: they are
`git diff` from the base above to linux-aurora commit
`392bb3fa8b60034b1eaaec9d476feaa1de70730c` (the packager's local branch
`pr/macos-vm-beta`, recorded as `source_commit`) over the listed paths, so the
result is that commit's bytes for every one of them. That commit is local and
unpublished: it is not on `omacom/linux-aurora` or any public fork, so it
cannot be fetched from the recorded repository (`source_commit_public` is
false in [provenance.json](provenance.json)). The public base plus the two
patches is the reproducible source; the comparison with the source commit is
the packager's record. The prerequisite holds the 10 SEP
prerequisite files outside the ioctl layer (`der.rs`, `keybag.rs`,
`profile.rs`, `sep.rs`, `shim.h`, `shim.rs`, `sks.rs`, `store_shim.c`,
`xart_guard.rs` and `tools/aurora-sep/XART-SAFETY.md`); the export patch
holds `bio.rs`, `sbio.rs`, `refkey.rs`, the uapi header and the userspace
tool. The tree between the two patches is a hash checkpoint only; it does
not build, because the kernel's `sep.rs` already uses `refkey.rs`'s ref-key
session. Kernel changes outside these paths (the diag per-probe reset in
`diag_shim.c`, packaging, Documentation, KVM, display and AES) are not
included. Preserve the per-file `GPL-2.0-only OR MIT` notices and
attribution from the kernel checkout.

What the kernel commit does, relative to the base, in these files:

- xART guard default: the base kernel's level 1 stays on every
  `apple,t6000`/`apple,t6001` board except the 14-inch M1 Max MacBook Pro.
  A `T6000_J314C` profile, picked by the board compatible `apple,j314c`
  (its diag profile reads `T6000/J314c`), is `T6000` with `xart_guard` 0,
  because J314c installs ran unguarded and hold Linux records the guard's
  list never saw, and level 1 refuses the pre-Linux record a cold-boot
  keybag create rewrites. On J314c the driver therefore does not restrict
  the enclave's xART rewrites or deletes, including records of other OSes
  on the Mac. Booting with `xart_guard=1` restores the guard there; records
  created while it was off are then refused like another OS's
  (`XART-SAFETY.md`).
- First-setup window: the base kernel's (level 1, warm-attach Macs, once per
  install, recorded as consumed before it opens, one kind-4 rewrite). No
  copy of the rewritten value is kept: the earlier prototype's
  `/var/lib/aurora-sep-xart-policy-previous.bin` is gone.
- Keybag create: an intent record still reads as `EEXIST` and blocks a new
  create, except after the enclave answered the create with a non-zero
  status, which created nothing.
- Machine ref-key: `refkey_attest_acl` (default 0) creates the key with an
  `oa`/`odel` ACL, on J314c only (elsewhere no key is created and the call
  fails with `EOPNOTSUPP`, naming the running profile). An existing key file
  is always loaded first; only when it is missing is a key created. Creation
  waits for the key store: while `/var/lib` is missing, read-only or on
  rootfs, tmpfs or ramfs, nothing is created or latched and the call returns
  `EAGAIN` (retry once `/var` is mounted); a store lost while persisting is
  handled the same way, after deleting the new key. Such a key is persisted
  only after a seal/unseal/sign round trip, which has not run on hardware
  yet; a key that fails it, or cannot be persisted, is deleted with `odel`
  and latched: no key is created again until reboot (`EKEYREJECTED`), though
  a key file that appears later still loads. The key is published atomically
  (`sep_store_publish()` in `store_shim.c`: an unnamed `O_TMPFILE` is
  written and synced, then linked in under the key name), so the file is
  either absent or complete and an existing one is never replaced; if one
  appears during creation, the new key is deleted and that file is loaded.
  Only a missing file reads as `ENOKEY`; any other open failure is returned
  as it is. A ref-key session mutex serialises creation, attestation and
  export. On the Sepos 13.5 key store, `SEP_BIO_ATTEST` signing now unlocks
  the designated identity session itself and fails with `EIO`, unloading
  the bag, if it cannot (Variant 5 keeps the lock-state change); a
  standalone sign on that path has not run on hardware. The attestation
  probes (`refkey_attest_probe`) and their logs are removed.
- Export ioctls (`SEP_BIO_EXPORT_ATTESTATION`, `SEP_BIO_SYSTEM_PUBLIC_KEY`):
  J314c only, `EOPNOTSUPP` on every other board before any exchange; held
  off during a system suspend; `SEP_BIO_SYSTEM_PUBLIC_KEY` requires its
  input data area to be all zero (`EINVAL` otherwise).

The source files contain no captured values. That source-publication check is
not a claim that running this code is private or suitable for production.
Review the diagnostic logging and guard policy before any deployment.

The AES diagnostic patches `0001` through `0004` under
`../patches/standalone-fairplay/aes-snapshot/` (recorded relative to
`contrib/apple-services`, its `patches_root`), followed by the optional UID1 IRQ
patch, also apply to the pinned kernel base. Their file paths do not overlap the
SEP changes. Patch `0002` has its Makefile and Kconfig integration context
rebased to that clean base, avoiding a dependency on an unrelated AES draft,
and its option now uses `depends on !APPLE_SIO_AES` (the earlier
`APPLE_SIO_AES = n` made it unselectable there). The snapshot driver source is
unchanged. Board activation remains explicit and separate.

These are the identity source prerequisites only. They do not include the two
macOS-guest KVM patches, and stock `linux-aurora` (including the `b798f2b…`
base above) does not carry those yet: a kernel built from this base alone
cannot run macOS guests. The source commit's unpublished branch carries them,
off by default: boot it with `kvm.emulate_nisv_ldst=1 kvm.apple_pauth=1`
(`omvm kvm-params apply`). omvm builds no kernel; until stock `linux-aurora`
carries the KVM patches, guests need the separate patched kernel described in
the repository [README "Kernel"](../../../README.md#kernel) and
[licensing notes](../../../LICENSING.md).

## QEMU

The recorded `760d1d0d29b07341409825eb55e760a52fd7d58f` revision is a local
integration result. Reconstruct its source from
[`steelbrain/qemu-reims-vgpu`](https://github.com/steelbrain/qemu-reims-vgpu)
commit `1b41f5f5db4d1067d023973b9bd74c7b341e0d28`, then apply the existing omvm
`patches/graphics/qemu/0001` through `0007` in order and
`patches/usb/0001-hw-usb-hcd-xhci-IOC-event-after-a-short-packet.patch`; these
two series paths are relative to the omvm repository root
([`../../../patches/`](../../../patches/)), not to this directory. The exact
filenames are recorded in [provenance.json](provenance.json) under
`qemu_public_base` (`patches_root`: repository root). All 30
touched files were checked against the recorded local integration revision.
The source result is reproducible without reproducing Git author metadata.

Then apply, in order (paths below are relative to this directory):

1. `qemu-identity-prerequisites.patch` from this directory.
2. `../patches/identity-20261110/cfg-host-identity.patch`.
3. `../patches/identity-20261110/qemu-aes-command-context.patch`.
4. `../patches/identity-20261110/virtio-qmp-backend-features.patch`.

Copy the preserved source snapshots into their QEMU destinations:

| Overlay source under `patches/identity-20261110/` | QEMU destination |
| --- | --- |
| `apple-identity.c` | `hw/vmapple/apple-identity.c` |
| `apple-identity.h` | `include/hw/vmapple/apple-identity.h` |
| `dma-mailbox.c` | `hw/vmapple/dma-mailbox.c` |
| `dma-mailbox.h` | `include/hw/vmapple/dma-mailbox.h` |
| `vmapple.c` | `hw/vmapple/vmapple.c` |
| `apple-fairplay.c` | `hw/vmapple/apple-fairplay.c` |

For the Linux backend, finish by applying
`../patches/standalone-fairplay/qemu-ofr2-completion.patch` in the QEMU checkout.
The prerequisite supplies the missing Kconfig/Meson wiring and earlier MLB
register support; the incremental host-register patch then applies exactly.
QEMU source remains GPL-2.0-or-later with existing notices preserved.

## Checks and limits

The checks below describe the source-preservation checkpoint. The
[validation record](../../../docs/apple-services.md#validation-record) also
records a fresh QEMU configure and a `ninja -n` dry-run build graph, but that
run was on 2026-11-14 at checkpoint `fd4794f`. It predates the 2026-12-08
rewrite of this patch's Kconfig and meson hunks (`depends on GNUTLS`,
`select VMAPPLE_IDENTITY if GNUTLS` and the `VMAPPLE_DMA_MAILBOX` and
`VMAPPLE_FAIRPLAY` symbols), so it does not cover the published chain: the
current Kconfig and meson text has not been through a configure.
`provenance.json` records this as `qemu_fresh_configure_current_chain`, not
performed. Full compilation, dependency rebuilds and runtime acceptance
remain separate.

Both prerequisite patches apply to their exact baselines. The SEP chain matches
the recorded pre-export hashes and reconstructs the existing relevant files.
The complete QEMU source chain matches the preserved implementation before the
separate OFR2 extension. Seven QEMU C files pass syntax checks with the existing
configured compiler flags. Six also passed `-Werror` at packaging time, when
the preserved identity snapshot still had zero-length-array initializer,
parentheses, diagnostic format and unused-variable warnings. On 2026-12-08 the
revised `apple-identity.c`, `vmapple.c` and `dma-mailbox.c` compiled with
`-Werror` against the reconstructed tree. `qemu-identity-prerequisites.patch`
makes `VMAPPLE_IDENTITY` depend on gnutls (`select VMAPPLE_IDENTITY if GNUTLS`
in Kconfig, `when: [gnutls, 'CONFIG_VMAPPLE_IDENTITY']` in meson), so vmapple
still configures without gnutls; the identity device is then not built, and
the revised `vmapple.c` refuses `identity=on` with an error instead of
aborting. `dma-mailbox.c` and `apple-fairplay.c` build under their own
`VMAPPLE_DMA_MAILBOX` and `VMAPPLE_FAIRPLAY` symbols, which `VMAPPLE` implies:
a default build has both, and a `--without-default-devices` build leaves them
out unless its device config enables them (`OMVM_MAILBOX=1` then fails with
an error). That `--without-default-devices` behaviour follows from the Kconfig
text and was not built. Like upstream's `VMAPPLE_VIRTIO_BLK`, the new
`VMAPPLE_IDENTITY` and `VMAPPLE_FAIRPLAY` symbols register virtio-pci devices
without `depends on VIRTIO_PCI`, and `VMAPPLE` only implies `PCI_DEVICES`.
`VMAPPLE` selects `VMAPPLE_IDENTITY` whenever gnutls is found and implies
`VMAPPLE_FAIRPLAY`, so any device config with `CONFIG_VMAPPLE=y` and without
`VIRTIO_PCI` is expected to fail at link, not only one that enables these
symbols by hand; such a config must enable `VIRTIO_PCI`, as vmapple's own
virtio-blk already requires. No such config was built. The AES
command-context corrections are off unless
`-global apple-aes.x-command-context=on` is given; with it off, `aes.c`
produces upstream's cipher output.

The SEP chain was regenerated on 2026-12-09 and checked by applying both
patches to the base and comparing every resulting file with the source
commit. It was not compiled here: no arm64 LLVM kernel toolchain was
available to this review, and the build, KUnit and hardware record of the
unpublished kernel branch cannot be checked from this directory. The
2026-12-08 compile and Rust parser results recorded in earlier revisions
applied to a prototype that this regeneration replaces; no Rust check covers
the published bytes. For the published QEMU chain, no configure, dry-run
build graph, full compile/link, guest run, hardware operation or reboot was
performed; the 2026-11-14 configure and dry run in the validation record
covered checkpoint `fd4794f` only. Source reconstruction is distinct from
those integration checks.

Unrelated KVM/PAC changes, display/power experiments, unreferenced driver drafts,
scratch copies and local toolchain settings are excluded from this directory.
